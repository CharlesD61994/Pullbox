"""Explicit, verified ownership of issues transferred into locally assembled TPBs.

A manifest alone never opts an issue into this registry. The future publication
transaction must enroll it deliberately, after the replacement has been verified.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import select

from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.library import LibraryFile
from pullbox.models.series import Series
from pullbox.models.tpb import TPBState

from .archive import recover_issue, safe, verified_archive
from .maps import Record, matches, put, state

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

PREFIX = "tpb-owned:"


def identity(issue: Issue) -> Record:
    return dict(
        issue_id=issue.id,
        comicvine_id=issue.comicvine_id,
        series_id=issue.series_id,
        number=issue.issue_number_text,
    )


def membership(manifest: Record, issue: Issue) -> bool:
    entries = [
        entry
        for entry in manifest.get("issues", [])
        if entry.get("ref", {}).get("issue_id") == issue.id
    ]
    if len(entries) != 1:
        return False
    entry = entries[0]
    return bool(
        entry.get("complete")
        and matches(entry["ref"], identity(issue))
        and entry.get("pages")
        and len(entry["pages"]) == entry.get("original_count")
    )


def manifest_root(data_dir: Path, manifest: Record) -> Path:
    staging = manifest.get("staging", "")
    if not isinstance(staging, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", staging):
        raise ValueError("Invalid membership staging directory")
    return safe(data_dir, staging)


async def valid_manifest(
    db: AsyncSession,
    data_dir: Path,
    key: str,
    cache: dict[str, Record],
) -> Record:
    """Hash each candidate archive at most once per reconciliation transaction."""
    if key not in cache:
        cache[key] = {}
        if not re.fullmatch(r"manifest:[0-9a-f]{64}", key):
            return {}
        manifest = await state(db, key)
        try:
            root = manifest_root(data_dir, manifest)
            await asyncio.to_thread(verified_archive, root, manifest)
        except (OSError, ValueError, KeyError, TypeError):
            return {}
        cache[key] = manifest
    return cache[key]


async def verified_sources(
    db: AsyncSession,
    data_dir: Path,
    issue_ids: set[int] | None = None,
    *,
    search_only: bool = False,
) -> dict[int, Record]:
    """Find verified sources for deliberately enrolled issues, not arbitrary maps."""
    if issue_ids is not None and not issue_ids:
        return {}
    rows = []
    if issue_ids is None:
        rows = (await db.scalars(select(TPBState).where(TPBState.key.startswith(PREFIX)))).all()
    else:
        keys = [PREFIX + str(i) for i in sorted(issue_ids)]
        for start in range(0, len(keys), 500):
            rows.extend(
                (await db.scalars(
                    select(TPBState).where(TPBState.key.in_(keys[start:start + 500]))
                )).all()
            )
    cache: dict[str, Record] = {}
    result: dict[int, Record] = {}
    for row in rows:
        ref = row.value.get("ref", {})
        issue_id = ref.get("issue_id")
        if not isinstance(issue_id, int) or row.key != PREFIX + str(issue_id):
            continue
        issue = await db.get(Issue, issue_id)
        if (
            issue is None
            or not matches(ref, identity(issue))
            or issue.manual_skip
            or issue.status == IssueStatus.DOWNLOADING
            or (search_only and issue.status not in {IssueStatus.WANTED, IssueStatus.SKIPPED})
        ):
            continue
        for key in row.value.get("manifests", []):
            manifest = await valid_manifest(db, data_dir, key, cache)
            if membership(manifest, issue):
                result[issue_id] = manifest
                break
    return result


async def recovered_source(db: AsyncSession, data_dir: Path, issue: Issue) -> Path:
    manifests = await verified_sources(db, data_dir, {issue.id})
    manifest = manifests.get(issue.id)
    if not manifest:
        raise ValueError(f"No complete verified TPB source for issue {issue.id}")
    return await asyncio.to_thread(
        recover_issue, manifest_root(data_dir, manifest), manifest, issue.id
    )


async def search_exclusions(db: AsyncSession, issue_ids: set[int] | None = None) -> set[int]:
    """Recheck real archives before suppressing automatic acquisition."""
    from pullbox.config import get_settings

    return set(await verified_sources(
        db, get_settings().data_dir, issue_ids, search_only=True
    ))


async def register(
    db: AsyncSession, data_dir: Path, issue: Issue, manifest_key: str
) -> None:
    """Record deliberate ownership transfer; callers own the surrounding transaction."""
    manifest = await valid_manifest(db, data_dir, manifest_key, {})
    if (
        issue.status != IssueStatus.OWNED
        or issue.manual_skip
        or not membership(manifest, issue)
    ):
        raise ValueError("Cannot register incomplete or unverified TPB ownership")
    key = PREFIX + str(issue.id)
    old = await state(db, key)
    keys = old.get("manifests", []) if old.get("ref") == identity(issue) else []
    await put(db, key, {"ref": identity(issue), "manifests": list(dict.fromkeys([*keys, manifest_key]))})


async def reconcile(db: AsyncSession, data_dir: Path) -> int:
    """Restore native Owned only for explicit records with verified complete content.

    Never delete a LibraryFile or change manual skips, active downloads, or issues
    with individual associations here. Invalid ownership evidence is retained for
    review; a missing issue becomes wanted/skipped according to its series.
    """
    rows = (
        await db.scalars(select(TPBState).where(TPBState.key.startswith(PREFIX)))
    ).all()
    if not rows:
        return 0
    cache: dict[str, Record] = {}
    changed = 0
    for row in rows:
        ref = row.value.get("ref", {})
        issue_id = ref.get("issue_id")
        if not isinstance(issue_id, int) or row.key != PREFIX + str(issue_id):
            continue
        issue = await db.get(Issue, issue_id)
        if (
            issue is None
            or not matches(ref, identity(issue))
            or issue.manual_skip
            or issue.status == IssueStatus.DOWNLOADING
        ):
            continue
        if await db.scalar(select(LibraryFile.id).where(LibraryFile.issue_id == issue.id).limit(1)):
            continue
        valid = False
        for key in row.value.get("manifests", []):
            if membership(await valid_manifest(db, data_dir, key, cache), issue):
                valid = True
                break
        if valid:
            desired = IssueStatus.OWNED
        elif issue.status == IssueStatus.OWNED:
            series = await db.get(Series, issue.series_id)
            desired = IssueStatus.WANTED if series and series.monitored else IssueStatus.SKIPPED
        else:
            continue
        if issue.status != desired:
            issue.status = desired
            changed += 1
    return changed
