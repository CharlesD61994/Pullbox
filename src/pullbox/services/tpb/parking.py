"""Reversible private storage for uncollected managed issues in TPBs Only."""

from __future__ import annotations

import asyncio

from sqlalchemy import String, cast, select

from pullbox.models.issue import Issue, IssueStatus, IssueType
from pullbox.models.library import LibraryFile, LibraryFileStorageMode
from pullbox.models.tpb import TPBState

from . import transfer
from .archive import checksum
from .maps import Record, digest, preferences, put, state
from .ownership import PREFIX, identity, verified_sources


async def describe(db, settings, issue: Issue) -> Record:
    rows = (await db.scalars(select(LibraryFile).where(LibraryFile.issue_id == issue.id))).all()
    if len(rows) != 1 or rows[0].storage_mode != LibraryFileStorageMode.MANAGED:
        raise ValueError("One managed individual file required")
    f = rows[0]
    item = dict(ref=identity(issue), root_id=f.library_root_id, path=f.file_path, file_id=f.id)
    path = await transfer.checked_location(db, item)
    transfer.require_writable(path)
    await transfer.check_recovery_root(db, settings)
    sha = await asyncio.to_thread(checksum, path)
    return {**item, "sha256": sha, "file": transfer.file_record(f)}


async def actions(db, settings, sid: int, mode: str, collected: set[int], blocked: list) -> list:
    result = []
    prefs = await preferences(db)
    query = (
        select(Issue, TPBState.value)
        .outerjoin(TPBState, TPBState.key == PREFIX + cast(Issue.id, String))
        .where(Issue.series_id == sid, Issue.status == IssueStatus.OWNED)
        .order_by(Issue.id)
    )
    if mode != "tpbs":
        query = query.where(TPBState.key.is_not(None))
    for issue, own in await db.execute(query):
        if issue.id in collected or issue.issue_type == IssueType.TPB:
            continue
        parked = (own or {}).get("park")
        # Another series' TPB may already own this issue. Do not require a
        # phantom individual file or move an enrolled archive a second time.
        if not parked and (own or {}).get("manifests"):
            if await verified_sources(db, settings.data_dir, {issue.id}):
                if not await db.scalar(select(LibraryFile.id).where(LibraryFile.issue_id == issue.id)):
                    continue
        if not parked and mode != "tpbs":
            continue
        if mode == "tpbs" and not parked and prefs.in_place and prefs.replace_referenced:
            # The opt-in is confined to verified TPB membership. Leave standalone
            # references visible instead of parking them or blocking other books.
            modes = (
                await db.scalars(
                    select(LibraryFile.storage_mode).where(LibraryFile.issue_id == issue.id)
                )
            ).all()
            if modes == [LibraryFileStorageMode.REFERENCED]:
                continue
        try:
            if issue.manual_skip:
                raise ValueError("Skipped issue requires review")
            if parked:
                info = parked["item"]
                if info["ref"] != identity(issue) or digest(info) != parked["token"]:
                    raise ValueError("Invalid private storage record")
                if mode == "tpbs" and parked["phase"] == "stored":
                    continue
            else:
                info = await describe(db, settings, issue)
            result.append(
                dict(
                    action="park" if mode == "tpbs" else "unpark",
                    issue_id=issue.id,
                    volume=None,
                    number=issue.issue_number_text,
                    token=digest(info),
                )
            )
        except (ValueError, OSError) as exc:
            blocked.append({"volume": None, "reason": f"Issue {issue.id}: {exc}"})
    return result


async def apply(db, settings, sid: int, action: Record) -> None:
    """Commit verified backup intent before unlink. Commit completion with batch progress."""
    issue = await db.get(Issue, action["issue_id"])
    if (
        not issue
        or issue.series_id != sid
        or issue.manual_skip
        or issue.status != IssueStatus.OWNED
    ):
        raise ValueError("Issue changed during private transfer")
    key = PREFIX + str(issue.id)
    own = await state(db, key)
    park = own.get("park")
    token = action["token"]
    storing = action["action"] == "park"
    if not park and not storing:
        raise ValueError("Missing private storage journal")
    info = park["item"] if park else await describe(db, settings, issue)
    if digest(info) != token or info["ref"] != identity(issue):
        raise ValueError("Private transfer preview changed")
    path = await transfer.checked_location(db, info)
    await transfer.check_recovery_root(db, settings)
    backup = transfer.original_backup(settings, info)
    sha = info["sha256"]
    if not park:
        created = not backup.exists()
        await asyncio.to_thread(transfer.checked_copy, path, backup, sha)
        if created:
            await put(db, transfer.private_copy_key(info), {"path": str(backup), "sha256": sha})
        park = {"phase": "prepared", "item": info, "token": token, "previous": own}
        own = {
            "ref": identity(issue),
            "manifests": own.get("manifests", []),
            "park": park,
            "original": {"path": str(backup), "sha256": sha},
        }
        await put(db, key, own)
        await db.commit()
    if await asyncio.to_thread(checksum, backup) != sha:
        raise ValueError("Private recovery copy changed")
    if storing:
        if park["phase"] != "stored":
            f = await db.get(LibraryFile, info["file_id"])
            if not f or transfer.file_record(f) != info["file"]:
                raise ValueError("Private source association changed")
            await asyncio.to_thread(transfer.remove_checked, path, sha)
            await db.delete(f)
            await put(db, key, {**own, "park": {**park, "phase": "stored"}})
    else:
        await transfer.restore_file(db, issue, info, info["file"], backup, path)
        if park["previous"]:
            await put(db, key, park["previous"])
        else:
            await db.delete(await db.scalar(select(TPBState).where(TPBState.key == key)))
    await put(db, "in-place-scan", {"pending": True})
