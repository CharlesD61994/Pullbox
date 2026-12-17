"""Immutable staging objects. Source files are only ever opened for reading."""

import hashlib
import io
import os
import re
import uuid
import xml.etree.ElementTree as ET
from contextlib import contextmanager, nullcontext
from pathlib import Path
from zipfile import ZipFile, ZipInfo

from PIL import Image

from pullbox.core.archive import ArchiveReader
from pullbox.core.file_safety import has_archive_member_path_traversal
from pullbox.utilities.comicinfo import generate_comicinfo_xml

from .maps import Preferences

PAGE_LIMIT = 64 * 1024**2
IMAGES = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".tif", ".tiff", ".bmp", ".avif"}


def stamp(path: Path):
    if path.resolve() != path or path.is_symlink() or not path.is_file():
        raise ValueError(f"Missing or unsafe file: {path.name}")
    s = path.stat()
    return [s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns]


def checksum(path: Path) -> str:
    stamp(path)
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def safe(root: Path, name: str) -> Path:
    path = root / name
    if not path.is_relative_to(root) or path.resolve() != path or path.is_symlink():
        raise ValueError("Unsafe file path")
    return path


@contextmanager
def temporary(root: Path):
    path = safe(root, f".{uuid.uuid4().hex}.partial")
    root.mkdir(mode=0o750, parents=True, exist_ok=True)
    with path.open("xb") as out:
        try:
            yield path, out
        finally:
            path.unlink(missing_ok=True)


def install(root, path, out, suffix):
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


def metadata(series, book, refs, count, covered):
    published = book.get("published")
    notes = (
        "Locally assembled TPB from individual issues. Not a retail digital edition. "
        + ", ".join(refs)
    )
    if book["missing_extras"]:
        notes += ". Missing collection content: " + book["missing_extras"]
    values = dict(
        Series=f"{series} (TPBs)",
        Number=book["volume"],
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
    return ET.tostring(xml, encoding="utf-8", xml_declaration=True)


def natural(name):
    return [int(x) if x.isdigit() else x.casefold() for x in re.split(r"([0-9]+)", name)]


def pages(reader):
    members = reader.list_members()
    if len(members) > 15000 or sum(m.size for m in members) > 4 * 1024**3:
        raise ValueError("Archive exceeds issue limits")
    names = []
    for m in members:
        if m.is_link or has_archive_member_path_traversal(m.name):
            raise ValueError("Unsafe archive member")
        if not m.is_regular_file or "__MACOSX" in m.name or Path(m.name).name.startswith("."):
            continue
        if Path(m.name).suffix.lower() in IMAGES:
            if not 0 < m.size <= PAGE_LIMIT:
                raise ValueError("Invalid page size")
            names.append(m.name)
        elif Path(m.name).suffix.lower() not in {".xml", ".txt", ".nfo", ".json", ".db", ".ini"}:
            raise ValueError(f"Unsupported member: {m.name[:80]}")
    if not names or len(names) != len(set(names)):
        raise ValueError("No readable pages or duplicate filenames")
    return sorted(names, key=lambda n: (natural(n), n))


def assemble(
    root: Path,
    series: str,
    book: dict,
    sources: list[Path],
    refs: list[str],
    cover: str,
    prefs: Preferences,
    progress=lambda i: None,
):
    if len(sources) != len(book["issues"]) or not sources or book["confidence"] == "estimated":
        raise ValueError("Incomplete or estimated mapping")
    original = [stamp(p) for p in sources]
    if len({tuple(x[:2]) for x in original}) != len(original):
        raise ValueError("More than one issue points to the same file.")
    expected = []
    size = 0

    def append(archive, data, suffix):
        nonlocal size
        size += len(data)
        if size > 16 * 1024**3 or len(expected) >= 30000:
            raise ValueError("TPB exceeds safety budget")
        with Image.open(io.BytesIO(data)) as im:
            if im.width * im.height > 50000000:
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
                reader = ArchiveReader(source)
                names = pages(reader)
                if not prefs.preserve and len(names) > 1:
                    names = names[1:]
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
                progress(i + 1)
            xml = metadata(series, book, refs, len(expected), bool(cover))
            z.writestr(ZipInfo("ComicInfo.xml"), xml)
        out.flush()
        with ZipFile(path) as z:
            if (
                z.namelist() != [n for n, _ in expected] + ["ComicInfo.xml"]
                or z.read("ComicInfo.xml") != xml
            ):
                raise ValueError("Archive verification failed")
            ET.fromstring(xml)
            for name, sha in expected:
                if hashlib.sha256(z.read(name)).digest() != sha:
                    raise ValueError("Page verification failed")
        if original != [stamp(p) for p in sources]:
            raise ValueError("Source changed during assembly. Retry.")
        return install(root, path, out, ".cbz")
