"""Immutable staging objects. Source files are only ever opened for reading."""

import base64
import hashlib
import io
import json
import os
import re
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import BinaryIO
from zipfile import ZipFile, ZipInfo

from PIL import Image

from pullbox.core.archive import ArchiveReader, comicinfo_member_sort_key
from pullbox.core.file_safety import has_archive_member_path_traversal
from pullbox.core.page_sources import ReaderResourceLimits, detect_comic_format
from pullbox.core.page_sources.archive import validate_archive_members
from pullbox.core.page_sources.base import media_type_for_name
from pullbox.utilities.comicinfo import generate_comicinfo_xml

from .maps import Preferences, Record

PAGE_LIMIT = 64 * 1024**2
METADATA_LIMIT = 1024**2
LIMITS = ReaderResourceLimits(max_page_bytes=PAGE_LIMIT, max_image_pixels=50_000_000)


def stamp(path: Path) -> list[int]:
    if path.resolve() != path or path.is_symlink() or not path.is_file():
        raise ValueError(f"Missing or unsafe file: {path.name}")
    s = path.stat()
    return [s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns]


def checksum(path: Path) -> str:
    """Reuse a digest only while device, inode, size, mtime and ctime agree."""
    before = tuple(stamp(path))
    result = _hash_version(path, before)
    if tuple(stamp(path)) != before:
        raise ValueError("File changed during checksum verification")
    return result


@lru_cache(maxsize=8192)
def _hash_version(path: Path, version: tuple[int, ...]) -> str:
    with path.open("rb") as f:
        info = os.fstat(f.fileno())
        if (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns) != version:
            raise ValueError("File changed while opening")
        return hashlib.file_digest(f, "sha256").hexdigest()


def safe(root: Path, name: str) -> Path:
    path = root / name
    if not path.is_relative_to(root) or path.resolve() != path or path.is_symlink():
        raise ValueError("Unsafe file path")
    return path


@contextmanager
def temporary(root: Path) -> Iterator[tuple[Path, BinaryIO]]:
    path = safe(root, f".{uuid.uuid4().hex}.partial")
    root.mkdir(mode=0o750, parents=True, exist_ok=True)
    with path.open("xb") as out:
        try:
            yield path, out
        finally:
            path.unlink(missing_ok=True)


def install(root: Path, path: Path, out: BinaryIO, suffix: str) -> str:
    out.flush()
    os.fsync(out.fileno())
    sha = checksum(path)
    name = sha + suffix
    target = safe(root, name)
    try:
        os.link(path, target)
    except FileExistsError:
        if checksum(target) != sha:
            raise ValueError("Staged object has changed. Quarantine it before retrying.") from None
    return name


def store(root: Path, data: bytes, suffix: str) -> str:
    with temporary(root) as (path, out):
        out.write(data)
        return install(root, path, out, suffix)


def metadata(series: str, book: Record, refs: list[str], count: int, covered: bool) -> bytes:
    published = book.get("published")
    notes = (
        "Locally assembled TPB from individual issues. Not a retail digital edition. "
        + ", ".join(refs)
    )
    if book["missing_extras"]:
        notes += ". Missing collection content: " + book["missing_extras"]
    values = dict(
        Series=f"{series} (TPBs)",
        **({"Number": book["volume"]} if book["volume"] is not None else {}),
        Title=book["title"],
        Summary=book["summary"],
        Publisher=book["publisher"],
        Format="Trade Paperback" if book["edition"] == "paperback" else book["edition"].title(),
        Notes=notes,
        LanguageISO=book["language"],
        PageCount=count,
        **book["creators"],
    )
    if published:
        values.update(zip(("Year", "Month", "Day"), published.split("-"), strict=True))
    if book["collection_cv"]:
        values["Web"] = f"https://comicvine.gamespot.com/issue/4000-{book['collection_cv']}/"
    xml = ET.fromstring(generate_comicinfo_xml(values))
    ET.SubElement(xml, "Manga").text = "No"
    if book["isbn"]:
        ET.SubElement(xml, "GTIN").text = book["isbn"]
    if covered:
        ET.SubElement(ET.SubElement(xml, "Pages"), "Page", Image="0", Type="FrontCover")
    data: bytes = ET.tostring(xml, encoding="utf-8", xml_declaration=True)
    return data


def pages(reader: ArchiveReader) -> list[str]:
    if detect_comic_format(reader.path).value != reader.format:
        raise ValueError("Archive format mismatch")
    members = reader.list_members()
    if len(members) > LIMITS.max_entries:
        raise ValueError("Too many archive members")
    originals = {}
    for m in members:
        if m.is_link or has_archive_member_path_traversal(m.name):
            raise ValueError("Unsafe archive member")
        normalized = m.name.replace(chr(92), "/")
        if not m.is_regular_file or any(
            part.startswith(".") or part == "__MACOSX" for part in normalized.split("/")
        ):
            continue
        if media_type_for_name(normalized):
            if not 0 < m.size <= LIMITS.max_page_bytes:
                raise ValueError("Invalid page size")
            if normalized in originals:
                raise ValueError("Duplicate page names")
            originals[normalized] = m.name
        elif Path(m.name).suffix.lower() not in {".xml", ".txt", ".nfo", ".json", ".db", ".ini"}:
            raise ValueError(f"Unsupported member: {m.name[:80]}")
    ordered = validate_archive_members(members, LIMITS)
    if not ordered or len(ordered) != len(originals):
        raise ValueError("No readable pages or ambiguous filenames")
    return [originals[n] for n in ordered]


@dataclass(frozen=True)
class CollectedIssue:
    """Read a published issue in place without materializing another archive."""

    path: Path
    entry: Record
    sha256: str


INDEX = "Pullbox.json"


def index_bytes(memberships: list[Record], cover_pages: int) -> bytes:
    return json.dumps(
        {"version": 1, "cover_pages": cover_pages, "issues": memberships},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode()


def read_page(source: ZipFile, page: Record, position: int) -> bytes:
    member = page["member"]
    if not re.fullmatch(r"[0-9]{6}[.][a-z0-9]+", member) or int(member.split(".")[0]) != position:
        raise ValueError("Invalid issue page mapping")
    with source.open(member) as stream:
        data = stream.read(PAGE_LIMIT + 1)
    if len(data) > PAGE_LIMIT or hashlib.sha256(data).hexdigest() != page["sha256"]:
        raise ValueError("Recovered page checksum mismatch")
    return data


def issue_xml(entry: Record) -> bytes | None:
    if entry["comicinfo"] is None:
        return None
    xml = base64.b64decode(entry["comicinfo"], validate=True)
    if len(xml) > METADATA_LIMIT:
        raise ValueError("Issue metadata exceeds safety limit")
    return xml


def verify_disassembly(path: Path, manifest: Record) -> None:
    """Prove that every original page can be read from the actual destination."""
    if checksum(path) != manifest["sha256"] or not manifest.get("indexed"):
        raise ValueError("No verified disassembly index")
    before = stamp(path)
    entries, covers = manifest["issues"], manifest["cover_pages"]
    cursor = covers + 1
    with ZipFile(path) as source:
        expected = index_bytes(entries, covers)
        if source.getinfo(INDEX).file_size != len(expected) or source.read(INDEX) != expected:
            raise ValueError("Embedded issue index differs from the assembly manifest")
        if len(source.namelist()) != manifest["page_count"] + 2:
            raise ValueError("Unexpected TPB members")
        for entry in entries:
            pages = entry["pages"]
            if (
                not entry["complete"]
                or not pages
                or len(pages) != entry["original_count"]
                or entry["first_page"] != cursor
                or entry["last_page"] != cursor + len(pages) - 1
            ):
                raise ValueError("Incomplete or overlapping issue ranges")
            issue_xml(entry)
            for page in pages:
                read_page(source, page, cursor)
                cursor += 1
        if cursor != manifest["page_count"] + 1 or stamp(path) != before:
            raise ValueError("Incomplete or changed TPB")


def assemble(
    root: Path,
    series: str,
    book: Record,
    sources: list[Path | CollectedIssue],
    refs: list[str],
    cover: str,
    prefs: Preferences,
    progress: Callable[[int], None] = lambda i: None,
    *,
    manifest: Record | None = None,
    published: Path | None = None,
) -> str:
    if len(sources) != len(book["issues"]) or not sources or book["confidence"] == "estimated":
        raise ValueError("Incomplete or estimated mapping")
    paths = [s.path if isinstance(s, CollectedIssue) else s for s in sources]
    original = [stamp(p) for p in paths]
    identities = {
        (*info[:2], s.entry["ref"]["issue_id"] if isinstance(s, CollectedIssue) else None)
        for info, s in zip(original, sources, strict=True)
    }
    if len(identities) != len(original):
        raise ValueError("More than one issue points to the same file.")
    expected: list[tuple[str, bytes]] = []
    memberships: list[Record] = []
    size = 0
    indexed = prefs.in_place and manifest is not None

    def append(archive: ZipFile, data: bytes, suffix: str) -> None:
        nonlocal size
        size += len(data)
        if size > 16 * 1024**3 or len(expected) >= 30000:
            raise ValueError("TPB exceeds safety budget")
        with Image.open(io.BytesIO(data)) as im:
            if im.format != Image.registered_extensions().get(suffix):
                raise ValueError("Page extension disagrees with image format")
            if im.width * im.height > LIMITS.max_image_pixels:
                raise ValueError("Oversized page")
            if prefs.verify_pages:
                im.load()
            else:
                im.verify()
        name = f"{len(expected) + 1:06d}{suffix}"
        expected.append((name, hashlib.sha256(data).digest()))
        archive.writestr(ZipInfo(name), data)

    with temporary(root) as (path, out):
        with ZipFile(out, "w", allowZip64=True) as z:
            if cover:
                image = safe(root, cover)
                if checksum(image) != image.stem:
                    raise ValueError("Cover cache changed")
                append(z, image.read_bytes(), image.suffix)
            for i, source in enumerate(sources):
                if isinstance(source, CollectedIssue):
                    entry = source.entry
                    if (
                        checksum(source.path) != source.sha256
                        or not entry["complete"]
                        or entry["ref"]["issue_id"] != book["issues"][i]["issue_id"]
                    ):
                        raise ValueError("Published source changed")
                    first = len(expected)
                    with ZipFile(source.path) as volume:
                        for offset, page in enumerate(entry["pages"]):
                            data = read_page(volume, page, entry["first_page"] + offset)
                            append(z, data, Path(page["member"]).suffix)
                    memberships.append(
                        {
                            **entry,
                            "ref": book["issues"][i],
                            "label": refs[i],
                            "first_page": first + 1,
                            "last_page": len(expected),
                            "pages": [
                                dict(member=n, sha256=sha.hex()) for n, sha in expected[first:]
                            ],
                        }
                    )
                    progress(i + 1)
                    continue
                reader = ArchiveReader(source)
                names = pages(reader)
                original_count = len(names)
                if not prefs.preserve and len(names) > 1:
                    names = names[1:]
                first = len(expected)
                source_metadata = None
                if manifest is not None:
                    candidates = [
                        m.name
                        for m in reader.list_members()
                        if m.is_regular_file
                        and not m.is_link
                        and m.name.replace(chr(92), "/").split("/")[-1].casefold()
                        == "comicinfo.xml"
                    ]
                    if indexed:
                        # Do not discard sidecars, hidden pages or extra ComicInfo files.
                        regular = [m.name for m in reader.list_members() if m.is_regular_file]
                        if len(candidates) > 1 or sorted(regular) != sorted(names + candidates):
                            indexed = False
                    if candidates:
                        source_metadata = base64.b64encode(
                            reader.read_file(
                                min(candidates, key=comicinfo_member_sort_key),
                                max_bytes=METADATA_LIMIT,
                            )
                        ).decode("ascii")
                # Keep the central directory open for CBZs instead of parsing it per page.
                context = ZipFile(source) if reader.format == "cbz" else nullcontext()
                with context as source_zip:
                    for name in names:
                        if source_zip:
                            with source_zip.open(name) as member:
                                data = member.read(PAGE_LIMIT + 1)
                            if len(data) > PAGE_LIMIT:
                                raise ValueError("Page exceeds the safety limit")
                        else:
                            data = reader.read_file(name, max_bytes=PAGE_LIMIT)
                        append(z, data, Path(name).suffix.lower())
                if manifest is not None:
                    memberships.append(
                        dict(
                            ref=book["issues"][i],
                            label=refs[i],
                            source_name=source.name,
                            source_sha256=checksum(source),
                            source_size=original[i][2],
                            original_count=original_count,
                            first_page=first + 1,
                            last_page=len(expected),
                            complete=len(names) == original_count,
                            comicinfo=source_metadata,
                            pages=[dict(member=n, sha256=sha.hex()) for n, sha in expected[first:]],
                        )
                    )
                progress(i + 1)
            xml = metadata(series, book, refs, len(expected), bool(cover))
            if indexed:
                z.writestr(ZipInfo(INDEX), index_bytes(memberships, int(bool(cover))))
            z.writestr(ZipInfo("ComicInfo.xml"), xml)
        out.flush()
        with ZipFile(path) as z:
            if (
                z.namelist()
                != [n for n, _ in expected] + ([INDEX] if indexed else []) + ["ComicInfo.xml"]
                or (indexed and z.read(INDEX) != index_bytes(memberships, int(bool(cover))))
                or z.read("ComicInfo.xml") != xml
            ):
                raise ValueError("Archive verification failed")
            ET.fromstring(xml)
            for name, sha in expected:
                if hashlib.sha256(z.read(name)).digest() != sha:
                    raise ValueError("Page verification failed")
        if original != [stamp(p) for p in paths]:
            raise ValueError("Source changed during assembly. Retry.")
        if published and checksum(path) == checksum(published):
            # An explicit rebuild can produce exactly the already published file.
            name = checksum(published) + ".cbz"
        else:
            name = install(root, path, out, ".cbz")
        if manifest is not None:
            manifest.update(
                schema_version=1,
                indexed=indexed,
                archive=name,
                sha256=Path(name).stem,
                volume=book["volume"],
                **({"book_id": book["book_id"]} if book.get("book_id") else {}),
                cover_pages=int(bool(cover)),
                page_count=len(expected),
                issues=memberships,
            )
        return name


def verified_archive(root: Path, manifest: Record) -> Path:
    """Check the immutable artifact before trusting its membership evidence."""
    sha = manifest.get("sha256", "")
    if (
        manifest.get("schema_version") != 1
        or not isinstance(sha, str)
        or not re.fullmatch(r"[0-9a-f]{64}", sha)
        or manifest.get("archive") != sha + ".cbz"
    ):
        raise ValueError("Invalid TPB membership manifest")
    path = (
        Path(manifest["_published"])
        if "_published" in manifest
        else safe(root, manifest["archive"])
    )
    if checksum(path) != sha:
        raise ValueError("TPB checksum mismatch")
    return path


def recover_issue(
    root: Path, manifest: Record, issue_id: int, *, destination: Path | None = None
) -> Path:
    """Recreate a complete issue's pages and ComicInfo in a new CBZ.

    This is a new CBZ, not a byte-for-byte copy of the original archive.
    No original or published file is changed.
    """
    path = verified_archive(root, manifest)
    entries = [m for m in manifest["issues"] if m["ref"]["issue_id"] == issue_id]
    if len(entries) != 1:
        raise ValueError("Issue is absent or ambiguous in this TPB")
    entry = entries[0]
    pages = entry["pages"]
    first, last = entry["first_page"], entry["last_page"]
    if (
        not entry["complete"]
        or not pages
        or len(pages) != entry["original_count"]
        or len(pages) != last - first + 1
        or first <= manifest["cover_pages"]
        or last > manifest["page_count"]
    ):
        raise ValueError("Issue pages are incomplete")
    recovered = destination.parent if destination else safe(root, "recovered")
    before = stamp(path)
    with temporary(recovered) as (temp, out):
        with ZipFile(path) as source, ZipFile(out, "w", allowZip64=True) as target:
            for i, page in enumerate(pages):
                member = page["member"]
                data = read_page(source, page, first + i)
                target.writestr(ZipInfo(f"{i + 1:06d}{Path(member).suffix}"), data)
            xml = issue_xml(entry)
            if xml is not None:
                target.writestr(ZipInfo("ComicInfo.xml"), xml)
        out.flush()
        with ZipFile(temp) as result:
            if len(result.namelist()) != len(pages) + int(xml is not None):
                raise ValueError("Recovered archive verification failed")
            for i, page in enumerate(pages, 1):
                name = f"{i:06d}{Path(page['member']).suffix}"
                read_page(result, {**page, "member": name}, i)
            if xml is not None and result.read("ComicInfo.xml") != xml:
                raise ValueError("Recovered metadata verification failed")
        if stamp(path) != before or checksum(path) != manifest["sha256"]:
            raise ValueError("TPB changed during recovery")
        if destination is not None:
            os.fsync(out.fileno())
            expected = checksum(temp)
            try:
                os.link(temp, destination)
            except FileExistsError:
                if checksum(destination) != expected:
                    raise ValueError("Restoration destination contains another file") from None
            if checksum(destination) != expected:
                raise ValueError("Reconstructed issue failed verification")
            return destination
        return safe(recovered, install(recovered, temp, out, ".cbz"))
