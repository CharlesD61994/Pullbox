"""Explicit, verified ownership of issues transferred into locally assembled TPBs.

A manifest alone never opts an issue into this registry. The publication
transaction must enroll it deliberately, after the replacement has been verified.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import select, update

from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.library import LibraryFile, LibraryRoot
from pullbox.models.download import DownloadHistory
from pullbox.models.series import Series
from pullbox.models.tpb import TPBState

from .archive import CollectedIssue, checksum, recover_issue, safe, verified_archive
from .maps import INDIVIDUAL_KINDS, Record, active_download_filter, matches, put, state, valid_individual_file
from .scan_guard import active_transfers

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
        manifest = dict(await state(db, key))
        manifest.pop("_published", None)
        try:
            if token := manifest.get("publication"):
                from .transfer import journal

                row = await journal(db, token)
                review = row["review"]
                current = row.get("current_manifest", review["manifest"])
                pending = row.get("replacement_pending", {})
                if (
                    not row.get("single_copy")
                    or row["phase"] not in {"retiring", "retired", "restoring"}
                    or key not in {current, pending.get("manifest")}
                    or review["build_key"] != manifest["build_key"]
                ):
                    return {}
                expected = (
                    row.get("current_sha256", review["sha256"])
                    if key == current
                    else pending["sha256"]
                )
                if manifest["sha256"] != expected:
                    return {}
                manifest["_published"] = review["destination"]
            root = manifest_root(data_dir, manifest)
            await asyncio.to_thread(verified_archive, root, manifest)
        except (OSError, ValueError, KeyError, TypeError):
            return {}
        cache[key] = manifest
    return cache[key]


async def original_path(data_dir: Path, own: Record) -> Path | None:
    """Only trust a verified copy below private recovery storage."""
    original = own.get("original")
    if not original:
        return None
    try:
        path = safe(safe(data_dir, "tpb-recovery"), original["path"])
        if await asyncio.to_thread(checksum, path) == original["sha256"]:
            return path
    except (OSError, ValueError, KeyError):
        pass
    return None


def _enrollments():
    return (
        select(TPBState, Issue)
        .join(Issue, Issue.id == TPBState.value["ref"]["issue_id"].as_integer())
        .where(TPBState.key.startswith(PREFIX))
    )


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
    query = _enrollments()
    if search_only:
        query = query.where(Issue.status.in_((IssueStatus.WANTED, IssueStatus.SKIPPED)))
    rows = []
    if issue_ids is None:
        rows = (await db.execute(query)).all()
    else:
        keys = [PREFIX + str(i) for i in sorted(issue_ids)]
        for start in range(0, len(keys), 500):
            rows.extend(
                (await db.execute(query.where(TPBState.key.in_(keys[start : start + 500])))).all()
            )
    cache: dict[str, Record] = {}
    result: dict[int, Record] = {}
    for row, issue in rows:
        ref = row.value.get("ref", {})
        issue_id = ref.get("issue_id")
        if not isinstance(issue_id, int) or row.key != PREFIX + str(issue_id):
            continue
        if (
            not matches(ref, identity(issue))
            or issue.manual_skip
            or issue.status == IssueStatus.DOWNLOADING
        ):
            continue
        for key in reversed(row.value.get("manifests", [])):
            manifest = await valid_manifest(db, data_dir, key, cache)
            if membership(manifest, issue):
                result[issue_id] = manifest
                break
        if issue_id not in result and await original_path(data_dir, row.value):
            result[issue_id] = {
                "volume": None,
                "series_id": issue.series_id,
                "original": row.value["original"],
                "parked": bool(row.value.get("park")),
            }
    return result


async def recovered_source(db: AsyncSession, data_dir: Path, issue: Issue) -> Path | CollectedIssue:
    own = await state(db, PREFIX + str(issue.id))
    if (
        own.get("ref") == identity(issue)
        and not issue.manual_skip
        and issue.status != IssueStatus.DOWNLOADING
    ):
        original = await original_path(data_dir, own)
        if original:
            return original
    manifests = await verified_sources(db, data_dir, {issue.id})
    manifest = manifests.get(issue.id)
    if not manifest:
        raise ValueError(f"No complete verified TPB source for issue {issue.id}")
    if "_published" in manifest:
        entry = next(i for i in manifest["issues"] if i["ref"]["issue_id"] == issue.id)
        return CollectedIssue(Path(manifest["_published"]), entry, manifest["sha256"])
    return await asyncio.to_thread(
        recover_issue, manifest_root(data_dir, manifest), manifest, issue.id
    )


async def search_exclusions(db: AsyncSession, issue_ids: set[int] | None = None) -> set[int]:
    """Recheck real archives before suppressing automatic acquisition."""
    from pullbox.config import get_settings

    return set(await verified_sources(db, get_settings().data_dir, issue_ids, search_only=True))


async def register(
    db: AsyncSession,
    data_dir: Path,
    issue: Issue,
    manifest_key: str,
    *,
    original=None,
    single_copy=False,
) -> None:
    """Record deliberate ownership transfer; callers own the surrounding transaction."""
    manifest = await valid_manifest(db, data_dir, manifest_key, {})
    if issue.status != IssueStatus.OWNED or issue.manual_skip or not membership(manifest, issue):
        raise ValueError("Cannot register incomplete or unverified TPB ownership")
    key = PREFIX + str(issue.id)
    old = await state(db, key)
    if old.get("ref") != identity(issue):
        old = {}
    keys = old.get("manifests", [])
    if single_copy:
        old = {**old, "single_copy": True}
    if original:
        old = {**old, "original": original}
    await put(
        db,
        key,
        {**old, "ref": identity(issue), "manifests": list(dict.fromkeys([*keys, manifest_key]))},
    )


async def _legacy_backups(db: AsyncSession) -> dict[int, tuple[Record, Record]]:
    """Older transfers stored the exact copy only in the transfer journal."""
    result = {}
    for row in await active_transfers(db):
        if row["phase"] not in {"retiring", "retired"}:
            continue
        review = row["review"]
        by_id = {b["file_id"]: b for b in row.get("backups", [])}
        for item in review["sources"]:
            backup = by_id.get(item["file_id"])
            if backup and backup.get("sha256") == item["sha256"]:
                result[item["ref"]["issue_id"]] = (review, backup)
    return result


async def reconcile_individual_sources(db: AsyncSession, refs: list[Record]) -> int:
    """Repair stale native statuses only for exact referenced individual files.

    A registered, unique, enabled and present source is required. Never infer
    an issue from a filename, change a manual skip, replace a file, or interfere
    with an active acquisition. This runs for saved maps, not arbitrary proposals.
    """
    by_id = {}
    for ref in refs:
        if ref.get("issue_id") is not None:
            by_id.setdefault(ref["issue_id"], []).append(ref)
    ids = sorted(by_id)
    changed = 0
    for offset in range(0, len(ids), 500):
        batch = ids[offset:offset + 500]
        rows = await db.execute(
            select(Issue, LibraryFile, LibraryRoot)
            .join(LibraryFile, LibraryFile.issue_id == Issue.id)
            .join(LibraryRoot, LibraryRoot.id == LibraryFile.library_root_id)
            .where(Issue.id.in_(batch), Issue.issue_type.in_(INDIVIDUAL_KINDS),
                   Issue.manual_skip.is_(False),
                   Issue.status.in_({IssueStatus.SKIPPED, IssueStatus.WANTED, IssueStatus.UNKNOWN}))
        )
        candidates = {}
        duplicates = set()
        for issue, file, root in rows:
            if issue.id in candidates:
                duplicates.add(issue.id)
            candidates[issue.id] = (issue, file, root)
        for i, (issue, file, root) in candidates.items():
            if (i in duplicates or not root.enabled
                or not any(matches(ref, identity(issue)) for ref in by_id[i])
                or not valid_individual_file(file.file_path, root.path)):
                continue
            result = await db.execute(
                update(Issue).where(
                    Issue.id == i, Issue.status == issue.status, Issue.manual_skip.is_(False),
                    select(LibraryFile.id).where(LibraryFile.id == file.id,
                        LibraryFile.issue_id == Issue.id,
                        LibraryFile.file_path == file.file_path).exists(),
                    ~select(LibraryFile.id).where(LibraryFile.issue_id == Issue.id,
                        LibraryFile.id != file.id).exists(),
                    select(LibraryRoot.id).where(LibraryRoot.id == root.id,
                        LibraryRoot.enabled.is_(True)).exists(),
                    ~select(DownloadHistory.id).where(DownloadHistory.issue_id == Issue.id,
                        active_download_filter()).exists(),
                ).values(status=IssueStatus.OWNED).returning(Issue.id)
            )
            changed += int(result.scalar_one_or_none() is not None)
    return changed


async def reconcile(db: AsyncSession, data_dir: Path) -> int:
    """Restore native Owned only for explicit records with verified complete content.

    Never delete a LibraryFile or change manual skips, active downloads, or issues
    with individual associations here. Invalid ownership evidence is retained for
    review; a missing issue becomes wanted/skipped according to its series.
    """
    no_file = ~select(LibraryFile.id).where(LibraryFile.issue_id == Issue.id).exists()
    rows = (await db.execute(_enrollments().where(no_file))).all()
    legacy = None
    cache: dict[str, Record] = {}
    changed = 0
    for row, issue in rows:
        ref = row.value.get("ref", {})
        issue_id = ref.get("issue_id")
        if not isinstance(issue_id, int) or row.key != PREFIX + str(issue_id):
            continue
        if (
            not matches(ref, identity(issue))
            or issue.manual_skip
            or issue.status == IssueStatus.DOWNLOADING
        ):
            continue
        if "original" not in row.value and not row.value.get("single_copy"):
            if legacy is None:
                legacy = await _legacy_backups(db)
            if issue_id in legacy:
                review, backup = legacy[issue_id]
                if (
                    review["manifest"] in row.value.get("manifests", ())
                    and any(item["ref"] == ref for item in review["sources"])
                    and await original_path(data_dir, {"original": backup})
                ):
                    row.value = {**row.value, "original": backup}
        valid = False
        for key in reversed(row.value.get("manifests", [])):
            if membership(await valid_manifest(db, data_dir, key, cache), issue):
                valid = True
                break
        if valid or await original_path(data_dir, row.value):
            desired = IssueStatus.OWNED
        elif issue.status == IssueStatus.OWNED:
            series = await db.get(Series, issue.series_id)
            desired = IssueStatus.WANTED if series and series.monitored else IssueStatus.SKIPPED
        else:
            continue
        if issue.status != desired:
            # Never overwrite a concurrent skip, download or newly registered issue.
            result = await db.execute(
                update(Issue)
                .where(
                    Issue.id == issue.id,
                    Issue.status == issue.status,
                    Issue.manual_skip.is_(False),
                    no_file,
                )
                .values(status=desired)
                .returning(Issue.id)
            )
            changed += int(result.scalar_one_or_none() is not None)
    return changed
