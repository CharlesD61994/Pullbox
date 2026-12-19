"""Reader projection. Only private copies live here, never source inodes."""

import asyncio
import os
import re
import shutil
import uuid
from pathlib import Path
from urllib.parse import quote

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from pullbox.config import PullboxSettings
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.library import LibraryFile, LibraryRoot
from pullbox.models.series import Series
from pullbox.models.tpb import TPBPlan, TPBState

from .archive import checksum, recover_issue, safe, stamp, temporary
from .maps import Preferences, Record, build_key, digest, put, state
from .ownership import manifest_root, valid_manifest, verified_sources


def title(name: str) -> str:
    return re.sub(r"[^\w .()-]", "_", name)[:60].strip(". ") or "Untitled"


def archive_filename(book: Record) -> str:
    label = title(book["title"])
    if book["volume"] is not None:
        return f"TPB {book['volume']:04d} - {label}.cbz"
    # The suffix disambiguates sanitized/truncated titles. It is not an ordinal.
    return f"TPB - {label} [{book['isbn'] or format(book['book_id'], 'x')}].cbz"


def source_path(path: str, base: str) -> Path:
    if not Path(path).is_relative_to(base) or Path(path).suffix.lower() not in {
        ".cbz",
        ".cbr",
        ".cb7",
        ".cbt",
        ".pdf",
        ".epub",
    }:
        raise ValueError("Unsupported format or source outside its library")
    return Path(path)


type Projection = dict[str, tuple[Path, str | None]]


async def projection(db: AsyncSession, prefs: Preferences, settings: PullboxSettings) -> Projection:
    root = settings.tpb_reader_root
    if not root:
        return {}
    for directory in [
        settings.data_dir,
        settings.library_root,
        *map(Path, (await db.scalars(select(LibraryRoot.path))).all()),
    ]:
        if root.is_relative_to(directory.resolve()) or directory.resolve().is_relative_to(root):
            raise ValueError("Reader and source directories must be disjoint.")
    plans = (await db.execute(select(TPBPlan, Series.title).join(Series))).all()
    modes = {p.series_id: p.mode or prefs.mode for p, _ in plans}
    wanted: Projection = {}
    collected: set[int] = set()
    keys = {
        build_key(p.series_id, b): (p.series_id, name, b)
        for p, name in plans
        if modes[p.series_id] in {"tpbs", "latest"}
        for b in p.books
        if not b["missing_extras"]
    }
    if keys:
        for key, value in await db.execute(
            select(TPBState.key, TPBState.value).where(TPBState.key.in_(keys))
        ):
            sid, name, b = keys[key]
            if not value.get("file"):
                continue
            file = value["file"]
            path = safe(settings.data_dir / value["staging"], file)
            if not path.exists():
                manifest = await valid_manifest(
                    db, settings.data_dir, value.get("manifest", ""), {}
                )
                if "_published" in manifest:
                    path = Path(manifest["_published"])
            folder = f"{title(name)} ({sid}) - TPBs"
            relative = f"{folder}/{archive_filename(b)}"
            wanted[relative] = (path, Path(file).stem)
            collected.update(r["issue_id"] for r in b["issues"])
    if prefs.mode in {"issues", "latest"} or set(modes.values()) & {"issues", "latest"}:
        rows = await db.execute(
            select(
                Series.id,
                Series.title,
                Issue.id,
                Issue.issue_number_text,
                LibraryFile.file_path,
                LibraryRoot.path,
            )
            .select_from(Issue)
            .join(Series)
            .join(LibraryFile, LibraryFile.issue_id == Issue.id)
            .join(LibraryRoot)
            .where(Issue.status == IssueStatus.OWNED, LibraryRoot.enabled.is_(True))
        )
        individual_ids = set()
        for sid, name, i, num, issue_path, base in rows:
            individual_ids.add(i)
            mode = modes.get(sid, prefs.mode)
            if mode == "issues" or (mode == "latest" and i not in collected):
                source = source_path(issue_path, base)
                folder = f"{title(name)} ({sid})"
                name = f"{folder}/Issue {title(num or str(i))} ({i}){source.suffix.lower()}"
                if name in wanted:
                    raise ValueError(f"Multiple files for issue {i}. Resolve before publishing.")
                wanted[name] = (source, None)
        # A transferred issue has no LibraryFile row. Recreate a private CBZ
        # for the reader projection, never overwrite the original library.
        for i, manifest in (await verified_sources(db, settings.data_dir)).items():
            if i in individual_ids:
                continue
            issue = await db.get(Issue, i)
            if issue is None:
                continue
            sid = issue.series_id
            mode = modes.get(sid, prefs.mode)
            if mode != "issues" and not (mode == "latest" and i not in collected):
                continue
            series = await db.get(Series, sid)
            if series is None:
                continue
            if "original" in manifest:
                original = manifest["original"]
                path = Path(original["path"])
                name = f"{title(series.title)} ({sid})/Issue {title(issue.issue_number_text or str(i))} ({i}){path.suffix}"
                wanted[name] = (path, original["sha256"])
                continue
            source = await asyncio.to_thread(
                recover_issue, manifest_root(settings.data_dir, manifest), manifest, i
            )
            folder = f"{title(series.title)} ({sid})"
            name = f"{folder}/Issue {title(issue.issue_number_text or str(i))} ({i}).cbz"
            wanted[name] = (source, source.stem)
    return wanted


def prepare(
    root: Path, relative: str, src: Path, expected: str | None, previous: Record | None
) -> Record | None:
    dest = safe(root, "live/" + relative)
    before = stamp(src)
    if dest.exists():
        current = stamp(dest)
        if previous and previous.get("source") == before and previous.get("target") == current:
            return None
        if not previous or checksum(dest) not in (previous.get("sha"), previous.get("pending")):
            raise ValueError(f"Reader destination conflict: {relative}")
    sha = checksum(src)
    if expected and sha != expected:
        raise ValueError("Staged TPB checksum mismatch")
    return {"pending": sha, "source": before, "sha": previous.get("sha") if previous else None}


def publish(root: Path, relative: str, src: Path, record: Record) -> Record:
    dest = safe(root, "live/" + relative)
    sha = record["pending"]
    with temporary(dest.parent) as (tmp, out):
        with src.open("rb") as f:
            shutil.copyfileobj(f, out, 1024 * 1024)
        out.flush()
        os.fsync(out.fileno())
        if stamp(src) != record["source"] or checksum(tmp) != sha:
            raise ValueError("Source changed during reader copy")
        if dest.exists():
            if checksum(dest) not in {record["sha"], sha}:
                raise ValueError("Reader copy changed")
            os.replace(tmp, dest)
        else:
            os.link(tmp, dest)
    return {"source": record["source"], "sha": sha, "target": stamp(dest)}


def retire(root: Path, relative: str, record: Record) -> None:
    dest = safe(root, "live/" + relative)
    if dest.exists():
        if checksum(dest) not in {record.get("sha"), record.get("pending")}:
            raise ValueError("Refusing to retire a modified reader copy")
        target = safe(root, f"retired/{uuid.uuid4().hex}/{relative}")
        target.parent.mkdir(parents=True, mode=0o750)
        os.rename(dest, target)


async def sync_reader(
    factory: async_sessionmaker[AsyncSession], prefs: Preferences, settings: PullboxSettings
) -> None:
    root = settings.tpb_reader_root
    if not root:
        return
    if not root.is_absolute() or root.resolve() != root or not root.is_dir():
        raise ValueError("Mount a dedicated reader directory first.")
    async with factory() as db:
        wanted = await projection(db, prefs, settings)
        ledger = (
            await db.scalars(select(TPBState).where(TPBState.key.startswith("reader:")))
        ).all()
        known = {r.value["name"]: r for r in ledger}
        await db.commit()
        changed = False
        for name, (src, expected) in wanted.items():
            old = known.get(name)
            intent = await asyncio.to_thread(
                prepare, root, name, src, expected, old.value if old else None
            )
            if intent:
                if not old:
                    old = TPBState(key="reader:" + digest(name))
                    db.add(old)
                old.value = {"name": name, **intent}
                await db.commit()
                result = await asyncio.to_thread(publish, root, name, src, intent)
                old.value = {"name": name, **result}
                await db.commit()
                changed = True
        # Publish replacements before hiding anything in the reader.
        for name in known.keys() - wanted.keys():
            row = known[name]
            await asyncio.to_thread(retire, root, name, row.value)
            await db.delete(row)
            await db.commit()
            changed = True
        if changed and prefs.komga:
            await put(db, "scan", {"pending": True})
            await db.commit()
        if prefs.komga and await state(db, "scan"):
            await db.commit()
            url = (
                settings.tpb_komga_url.rstrip("/")
                + "/api/v1/libraries/"
                + quote(settings.tpb_komga_library, safe="")
                + "/scan"
            )
            async with httpx.AsyncClient(timeout=8, trust_env=False) as client:
                response = await client.post(url, headers={"X-API-Key": settings.tpb_komga_key})
                response.raise_for_status()
            await put(db, "scan", {})
            await db.commit()


async def scan_in_place(db: AsyncSession, prefs: Preferences, settings: PullboxSettings) -> bool:
    """Retry a durable scan request only after a successful library mutation."""
    pending = await state(db, "in-place-scan")
    if not prefs.komga or not pending.get("pending"):
        return False
    if not all((settings.tpb_komga_url, settings.tpb_komga_key, settings.tpb_komga_library)):
        return False
    await db.commit()
    url = (
        settings.tpb_komga_url.rstrip("/") + "/api/v1/libraries/"
        + quote(settings.tpb_komga_library, safe="") + "/scan"
    )
    try:
        async with httpx.AsyncClient(timeout=8, trust_env=False) as client:
            response = await client.post(url, headers={"X-API-Key": settings.tpb_komga_key})
            response.raise_for_status()
    except httpx.HTTPError:
        await put(db, "in-place-scan", {"pending": True, "status": "Komga scan failed; will retry"})
        await db.commit()
        return False
    await put(db, "in-place-scan", {"pending": False, "status": "Komga scan requested"})
    await db.commit()
    return True
