"""Prepare and stage an explicit in-place TPB conversion.

This internal service is deliberately not called by the background worker yet.
Retirement and rollback are internal operations; do not expose them until
scanner exclusion and native acquisition integration are complete.
"""

from __future__ import annotations

import asyncio
import os
import shutil
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import select

from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.library import FileFormat, LibraryFile, LibraryFileStorageMode, LibraryRoot, MatchConfidence
from pullbox.models.series import Series
from pullbox.models.tpb import TPBPlan, TPBState

from .archive import checksum, safe, stamp, temporary
from .maps import Record, build_key, digest, put, state
from .ownership import PREFIX, identity, manifest_root, membership, register, valid_manifest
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
    if previous.get("phase") == "staged":
        return previous
    if previous and previous.get("phase") not in {"prepared", "restored"}:
        raise ValueError("Transfer already retiring or retired")
    preexisting = (
        previous.get("preexisting", False)
        if previous.get("phase") == "prepared"
        else Path(review["destination"]).exists()
    )
    await put(db, key, {"review": review, "phase": "prepared", "preexisting": preexisting})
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
    result = {"review": review, "phase": "staged", "backups": backups, "preexisting": preexisting}
    await put(db, key, result)
    await db.commit()
    return result


def file_record(f: LibraryFile) -> Record:
    """Capture every mapped file field needed to restore the original association."""
    result = {}
    for column in LibraryFile.__table__.columns:
        value = getattr(f, column.key)
        result[column.key] = value.isoformat() if isinstance(value, datetime) else value
    return result


def restored_file(record: Record) -> LibraryFile:
    values = dict(record)
    for key in ("created_at", "updated_at", "file_modified_at"):
        if values.get(key):
            values[key] = datetime.fromisoformat(values[key])
    values["file_format"] = FileFormat(values["file_format"])
    values["match_confidence"] = MatchConfidence(values["match_confidence"])
    values["storage_mode"] = LibraryFileStorageMode(values["storage_mode"])
    return LibraryFile(**values)


async def journal(db: AsyncSession, token: str) -> Record:
    row = await state(db, "transfer:" + token)
    review = row.get("review", {})
    if not row or review.get("token") != token or digest(
        {k: v for k, v in review.items() if k != "token"}
    ) != token:
        raise ValueError("Unknown or invalid transfer journal")
    return row


async def checked_location(db: AsyncSession, item: Record) -> Path:
    root = await db.get(LibraryRoot, item["root_id"])
    if not root or not root.enabled or not root.allow_managed_writes:
        raise ValueError("Managed library root unavailable")
    path = source_path(item["path"], root.path)
    if path.resolve() != path or not path.is_relative_to(Path(root.path)):
        raise ValueError("Unsafe source path")
    return path


def remove_checked(path: Path, expected: str) -> None:
    """Remove only exact content, never a modified or symlinked archive."""
    if path.is_symlink() or path.resolve() != path:
        raise ValueError("Unsafe retirement path")
    if path.exists():
        before = stamp(path)
        if checksum(path) != expected or stamp(path) != before:
            raise ValueError("Refusing to retire changed file")
        path.unlink()


async def retire_sources(db: AsyncSession, settings: PullboxSettings, token: str) -> Record:
    """Enroll ownership before removing files; restart from durable intent.

    Caller must serialize library writes and exclude scanner activity. Kept
    internal until that integration exists.
    """
    row = await journal(db, token)
    review = row["review"]
    if row["phase"] == "retired":
        return row
    if row["phase"] not in {"staged", "retiring"}:
        raise ValueError("Transfer is not staged")
    dest = Path(review["destination"])
    if await asyncio.to_thread(checksum, dest) != review["sha256"]:
        raise ValueError("Published TPB changed")
    manifest = await valid_manifest(db, settings.data_dir, review["manifest"], {})
    if not manifest or manifest["sha256"] != review["sha256"]:
        raise ValueError("Verified TPB is unavailable")
    backups = {b["file_id"]: b for b in row["backups"]}
    if row["phase"] == "staged":
        current = await preview(db, settings, review["series_id"], review["volume"])
        if current != review:
            raise ValueError("Transfer changed; review again")
        files, previous_ownership = [], {}
        for item in review["sources"]:
            f = await db.get(LibraryFile, item["file_id"])
            issue = await db.get(Issue, item["ref"]["issue_id"])
            if f is None or issue is None:
                raise ValueError("Missing source association")
            backup = backups[item["file_id"]]
            if await asyncio.to_thread(checksum, Path(backup["path"])) != item["sha256"]:
                raise ValueError("Recovery backup changed")
            files.append(file_record(f))
            previous_ownership[str(issue.id)] = await state(db, PREFIX + str(issue.id))
            await register(db, settings.data_dir, issue, review["manifest"])
        row = {
            **row, "phase": "retiring", "files": files,
            "previous_ownership": previous_ownership, "retired_ids": [],
        }
        await put(db, "transfer:" + token, row)
        await db.commit()
    for item in review["sources"]:
        path = await checked_location(db, item)
        issue = await db.get(Issue, item["ref"]["issue_id"])
        if not issue or identity(issue) != item["ref"] or issue.manual_skip:
            raise ValueError("Issue identity or monitoring changed")
        backup = backups[item["file_id"]]
        if await asyncio.to_thread(checksum, Path(backup["path"])) != item["sha256"]:
            raise ValueError("Recovery backup changed")
        if await asyncio.to_thread(checksum, dest) != review["sha256"]:
            raise ValueError("Published TPB changed during retirement")
        f = await db.get(LibraryFile, item["file_id"])
        if f is not None and (
            f.issue_id != issue.id or f.file_path != str(path)
            or f.library_root_id != item["root_id"]
            or f.storage_mode != LibraryFileStorageMode.MANAGED
        ):
            raise ValueError("Source association changed")
        other = await db.scalar(
            select(LibraryFile.id).where(
                LibraryFile.issue_id == issue.id, LibraryFile.id != item["file_id"]
            ).limit(1)
        )
        if other:
            raise ValueError("New individual association requires review")
        if item["file_id"] in row["retired_ids"]:
            if path.exists() or f is not None:
                raise ValueError("Retired source reappeared")
            continue
        await asyncio.to_thread(remove_checked, path, item["sha256"])
        if f is not None:
            await db.delete(f)
        issue.status = IssueStatus.OWNED
        row = {**row, "retired_ids": [*row["retired_ids"], item["file_id"]]}
        await put(db, "transfer:" + token, row)
        await db.commit()
    row = {**row, "phase": "retired"}
    await put(db, "transfer:" + token, row)
    await put(db, "in-place-scan", {"pending": True})
    await db.commit()
    return row


async def restore_sources(db: AsyncSession, settings: PullboxSettings, token: str) -> Record:
    """Restore exact original archives and associations without clobbering."""
    row = await journal(db, token)
    if row["phase"] == "restored":
        return row
    if row["phase"] not in {"retiring", "retired", "restoring"}:
        raise ValueError("Transfer has no retired sources")
    review = row["review"]
    if row.get("replacement_pending"):
        raise ValueError("Finish pending TPB replacement before restoring")
    backups = {b["file_id"]: b for b in row["backups"]}
    files = {f["id"]: f for f in row["files"]}
    row = {**row, "phase": "restoring"}
    await put(db, "transfer:" + token, row)
    await db.commit()
    for item in review["sources"]:
        path = await checked_location(db, item)
        issue = await db.get(Issue, item["ref"]["issue_id"])
        if not issue or identity(issue) != item["ref"] or issue.manual_skip:
            raise ValueError("Issue changed; manual restoration required")
        original = files[item["file_id"]]
        existing = await db.get(LibraryFile, item["file_id"])
        if existing and (
            existing.issue_id != issue.id or existing.file_path != str(path)
            or existing.library_root_id != item["root_id"]
            or existing.storage_mode != LibraryFileStorageMode.MANAGED
        ):
            raise ValueError("Original file identifier has been reused")
        other = await db.scalar(
            select(LibraryFile.id).where(
                LibraryFile.id != item["file_id"],
                (LibraryFile.issue_id == issue.id) | (LibraryFile.file_path == str(path)),
            ).limit(1)
        )
        if other:
            raise ValueError("Restoration conflicts with existing library association")
        backup = backups[item["file_id"]]
        await asyncio.to_thread(checked_copy, Path(backup["path"]), path, item["sha256"])
        if existing is None:
            db.add(restored_file(original))
        issue.status = IssueStatus.OWNED
        # Remove only the enrollment created by this transfer; preserve any
        # unrelated TPB associations added in the meantime.
        own_key = PREFIX + str(issue.id)
        current = await state(db, own_key)
        previous = row["previous_ownership"].get(str(issue.id), {})
        keys = list(dict.fromkeys([
            *previous.get("manifests", []),
            *(k for k in current.get("manifests", [])
              if k not in {review["manifest"], *row.get("replacement_manifests", [])}),
        ]))
        if keys:
            await put(db, own_key, {"ref": identity(issue), "manifests": keys})
        else:
            own = await db.scalar(select(TPBState).where(TPBState.key == own_key))
            if own is not None:
                await db.delete(own)
        await db.commit()
    # Original issues and their associations are durable before hiding the TPB.
    if not row.get("preexisting"):
        await asyncio.to_thread(
            remove_checked, Path(review["destination"]), row.get("current_sha256", review["sha256"])
        )
    row = {**row, "phase": "restored"}
    await put(db, "transfer:" + token, row)
    await put(db, "in-place-scan", {"pending": True})
    await db.commit()
    return row


def issue_content(manifest: Record) -> list:
    """Compare actual ordered issue pages and metadata, excluding the TPB cover."""
    return [
        (entry["ref"], entry["original_count"], entry["comicinfo"],
         [p["sha256"] for p in entry["pages"]])
        for entry in manifest["issues"]
        if entry["complete"]
    ]


async def replacement_preview(db: AsyncSession, settings: PullboxSettings, row: Record) -> Record | None:
    """Permit only a rebuilt artifact with identical complete issue content."""
    review = row["review"]
    if row["phase"] != "retired":
        return None
    plan = await db.scalar(select(TPBPlan).where(TPBPlan.series_id == review["series_id"]))
    book = next((b for b in plan.books if b["volume"] == review["volume"]), None) if plan else None
    if not book or build_key(review["series_id"], book) != review["build_key"]:
        raise ValueError("Boundaries changed; restore before replacing")
    build = await state(db, review["build_key"])
    current = row.get("current_manifest", review["manifest"])
    target = row.get("replacement_pending", {}).get("manifest") or build.get("manifest")
    if not target or target == current:
        return None
    if row.get("preexisting"):
        raise ValueError("Preexisting destination requires manual replacement")
    if build.get("error") or build.get("queued"):
        raise ValueError("Wait for successful TPB rebuild")
    cache: dict[str, Record] = {}
    old = await valid_manifest(db, settings.data_dir, current, cache)
    new = await valid_manifest(db, settings.data_dir, target, cache)
    if (
        not old or not new or new.get("build_key") != review["build_key"]
        or len(old["issues"]) != len(new["issues"])
        or any(not i["complete"] for i in old["issues"] + new["issues"])
        or issue_content(old) != issue_content(new)
    ):
        raise ValueError("Rebuild changes issue content; restore before replacing")
    return {"action": "refresh", "volume": review["volume"], "token": review["token"],
            "manifest": target, "sha256": new["sha256"]}


def replace_verified(source: Path, dest: Path, old_sha: str, new_sha: str) -> None:
    before = stamp(dest)
    found = checksum(dest)
    if found == new_sha:
        return
    if found != old_sha:
        raise ValueError("Published TPB changed; refusing replacement")
    with temporary(dest.parent) as (tmp, out):
        with source.open("rb") as stream:
            shutil.copyfileobj(stream, out, 1024 * 1024)
        out.flush()
        os.fsync(out.fileno())
        if checksum(tmp) != new_sha or stamp(dest) != before or checksum(dest) != old_sha:
            raise ValueError("TPB replacement verification failed")
        os.replace(tmp, dest)
    if checksum(dest) != new_sha:
        raise ValueError("Published replacement verification failed")


async def refresh_published(db: AsyncSession, settings: PullboxSettings, action: Record) -> Record:
    """Replace an existing verified TPB under exclusive maintenance; retain backups."""
    token = action["token"]
    row = await journal(db, token)
    review = row["review"]
    if row.get("current_manifest", review["manifest"]) == action["manifest"]:
        return row
    if await replacement_preview(db, settings, row) != action:
        raise ValueError("TPB replacement preview changed")
    new = await valid_manifest(db, settings.data_dir, action["manifest"], {})
    dest = Path(review["destination"])
    for item in review["sources"]:
        source = await checked_location(db, item)
        if source.parent != dest.parent:
            raise ValueError("Published TPB directory changed")
        issue = await db.get(Issue, item["ref"]["issue_id"])
        if not issue or identity(issue) != item["ref"] or not membership(new, issue):
            raise ValueError("Issue identity changed")
        await register(db, settings.data_dir, issue, action["manifest"])
    row = {**row, "replacement_pending": {"manifest": action["manifest"], "sha256": action["sha256"]}}
    await put(db, "transfer:" + token, row)
    await db.commit()
    src = safe(manifest_root(settings.data_dir, new), new["archive"])
    await asyncio.to_thread(replace_verified, src, dest, row.get("current_sha256", review["sha256"]), action["sha256"])
    row = {**row, "current_manifest": action["manifest"], "current_sha256": action["sha256"],
           "replacement_manifests": list(dict.fromkeys([*row.get("replacement_manifests", []), action["manifest"]]))}
    row.pop("replacement_pending", None)
    await put(db, "transfer:" + token, row)
    await put(db, "in-place-scan", {"pending": True})
    await db.commit()
    return row
