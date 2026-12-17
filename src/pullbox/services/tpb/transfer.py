"""Prepare and stage an explicit in-place TPB conversion.

This internal service is deliberately not called by the background worker yet.
It never retires a source; the next phase connects the durable journal to
library scans, ownership registration and reversible source retirement.
"""

from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import select

from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.library import LibraryFile, LibraryFileStorageMode, LibraryRoot
from pullbox.models.series import Series
from pullbox.models.tpb import TPBPlan

from .archive import checksum, safe, stamp, temporary
from .maps import Record, build_key, digest, put, state
from .ownership import identity, manifest_root, membership, valid_manifest
from .publication import source_path, title

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.config import PullboxSettings


def checked_copy(source: Path, dest: Path, expected: str) -> None:
    """Copy without clobbering; verify source, temporary copy and destination."""
    before = stamp(source)
    if checksum(source) != expected:
        raise ValueError("Source changed since assembly")
    if dest.exists():
        if checksum(dest) != expected:
            raise ValueError("Destination already contains different content")
        return
    with temporary(dest.parent) as (tmp, out):
        with source.open("rb") as stream:
            shutil.copyfileobj(stream, out, 1024 * 1024)
        out.flush()
        os.fsync(out.fileno())
        if stamp(source) != before or checksum(tmp) != expected:
            raise ValueError("Source changed during transfer")
        try:
            os.link(tmp, dest)
        except FileExistsError:
            if checksum(dest) != expected:
                raise ValueError("Destination changed during transfer") from None
    if checksum(dest) != expected:
        raise ValueError("Published copy failed verification")


async def preview(
    db: AsyncSession, settings: PullboxSettings, sid: int, volume: int
) -> Record:
    """Build an exact, reviewable plan for a fully assembled managed TPB."""
    plan = await db.scalar(select(TPBPlan).where(TPBPlan.series_id == sid))
    series = await db.get(Series, sid)
    book = next((b for b in plan.books if b["volume"] == volume), None) if plan else None
    if not series or not book or book["missing_extras"] or book["confidence"] == "estimated":
        raise ValueError("TPB boundaries or collection contents are incomplete")
    key = build_key(sid, book)
    build = await state(db, key)
    if not build.get("manifest") or build.get("error") or build.get("queued"):
        raise ValueError("Assemble or rebuild this TPB first")
    manifest = await valid_manifest(db, settings.data_dir, build["manifest"], {})
    if (
        not manifest
        or manifest.get("build_key") != key
        or manifest.get("archive") != build.get("file")
    ):
        raise ValueError("No valid assembly manifest")
    sources = []
    parent = None
    root_id = None
    for ref, entry in zip(book["issues"], manifest["issues"], strict=True):
        issue = await db.get(Issue, ref["issue_id"])
        if (
            not issue
            or issue.series_id != sid
            or issue.status != IssueStatus.OWNED
            or issue.manual_skip
            or entry.get("ref") != ref
            or not membership(manifest, issue)
        ):
            raise ValueError("Incomplete or cross-series issue requires manual review")
        rows = (
            await db.execute(
                select(LibraryFile, LibraryRoot)
                .join(LibraryRoot, LibraryRoot.id == LibraryFile.library_root_id)
                .where(LibraryFile.issue_id == issue.id)
            )
        ).all()
        if len(rows) != 1:
            raise ValueError(f"Issue {issue.id} requires one individual source")
        f, root = rows[0]
        if (
            f.storage_mode != LibraryFileStorageMode.MANAGED
            or not root.enabled
            or not root.allow_managed_writes
        ):
            raise ValueError("Referenced or read-only files cannot be replaced")
        path = source_path(f.file_path, root.path)
        if not path.is_relative_to(Path(root.path)) or path.resolve() != path:
            raise ValueError("Unsafe library source")
        if parent is None:
            parent, root_id = path.parent, root.id
        if parent != path.parent or root_id != root.id:
            raise ValueError("Issues must share one managed series directory")
        sha = entry.get("source_sha256")
        if not sha or entry.get("source_name") != path.name:
            raise ValueError("Reassemble to establish the exact original source")
        if await asyncio.to_thread(checksum, path) != sha:
            raise ValueError(f"Issue {issue.id} changed since assembly")
        sources.append(dict(
            ref=identity(issue), file_id=f.id, root_id=root.id,
            path=str(path), sha256=sha, size=entry["source_size"],
        ))
    if not sources or parent is None:
        raise ValueError("No individual sources")
    if len({s["path"] for s in sources}) != len(sources):
        raise ValueError("Duplicate source paths")
    # Use a recognizable name; a later scanner integration will reserve this path.
    dest = safe(parent, f"TPB {volume:04d} - {title(book['title'])}.cbz")
    if str(dest) in {s["path"] for s in sources} or await db.scalar(
        select(LibraryFile.id).where(LibraryFile.file_path == str(dest)).limit(1)
    ):
        raise ValueError("TPB destination conflicts with a registered issue")
    if dest.exists() and await asyncio.to_thread(checksum, dest) != manifest["sha256"]:
        raise ValueError("TPB destination already exists with different content")
    # Recovery stays outside every registered source root.
    recovery = safe(settings.data_dir, "tpb-recovery")
    for base in (await db.scalars(select(LibraryRoot.path))).all():
        source_root = Path(base).resolve()
        if recovery.is_relative_to(source_root) or source_root.is_relative_to(recovery):
            raise ValueError("Recovery and source roots must be disjoint")
    result = dict(
        series_id=sid, volume=volume, revision=plan.revision,
        manifest=build["manifest"], build_key=key, destination=str(dest),
        sha256=manifest["sha256"], sources=sources,
    )
    return {**result, "token": digest(result)}


async def stage(
    db: AsyncSession, settings: PullboxSettings, sid: int, volume: int, token: str
) -> Record:
    """Persist intent, back up exact originals, and publish a verified TPB.

    The journal can be resumed using the same reviewed plan. Source files and
    LibraryFile rows are intentionally untouched.
    """
    review = await preview(db, settings, sid, volume)
    if review["token"] != token:
        raise ValueError("Transfer preview changed; review again")
    key = "transfer:" + token
    previous = await state(db, key)
    if previous and previous.get("review") != review:
        raise ValueError("Conflicting transfer journal")
    await put(db, key, {"review": review, "phase": "prepared"})
    await db.commit()
    backup_root = safe(settings.data_dir, "tpb-recovery/" + token)
    backups = []
    for item in review["sources"]:
        path = Path(item["path"])
        backup = safe(backup_root, f"{item['file_id']}{path.suffix.lower()}")
        await asyncio.to_thread(checked_copy, path, backup, item["sha256"])
        backups.append({"file_id": item["file_id"], "path": str(backup), "sha256": item["sha256"]})
    manifest = await valid_manifest(db, settings.data_dir, review["manifest"], {})
    if not manifest or manifest["sha256"] != review["sha256"]:
        raise ValueError("Assembly changed before publication")
    src = safe(manifest_root(settings.data_dir, manifest), manifest["archive"])
    dest = Path(review["destination"])
    await asyncio.to_thread(checked_copy, src, dest, review["sha256"])
    result = {"review": review, "phase": "staged", "backups": backups}
    await put(db, key, result)
    await db.commit()
    return result
