"""Journaled in-place transfers under exclusive library admission."""

from __future__ import annotations

import asyncio
import os
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import select

from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.library import (
    FileFormat,
    LibraryFile,
    LibraryFileStorageMode,
    LibraryRoot,
    MatchConfidence,
)
from pullbox.models.series import Series
from pullbox.models.tpb import TPBPlan, TPBState

from .archive import checksum, recover_issue, safe, stamp, temporary, verify_disassembly
from .maps import Record, addressed, book_key, build_key, digest, preferences, put, state
from .ownership import PREFIX, identity, manifest_root, membership, register, valid_manifest
from .publication import archive_filename, source_path
from .scan_guard import active_transfers

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.config import PullboxSettings


def require_writable(path: Path) -> None:
    if path.exists() and (not path.stat().st_mode & 0o222 or not os.access(path, os.W_OK)):
        raise ValueError("Read-only archive requires manual review")


def sync_directory(path: Path) -> None:
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def checked_copy(source: Path, dest: Path, expected: str) -> None:
    """Copy without clobbering; verify source, temporary copy and destination."""
    before = stamp(source)
    if checksum(source) != expected:
        raise ValueError("Source changed since assembly")
    if dest.exists():
        if checksum(dest) != expected:
            raise ValueError("Destination already contains different content")
        sync_directory(dest.parent)
        return
    missing = []
    parent = dest.parent
    while not parent.exists():
        missing.append(parent.parent)
        parent = parent.parent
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
    sync_directory(dest.parent)
    for directory in missing:
        sync_directory(directory)


def rebuilt_path(path: Path) -> Path:
    return path if path.suffix.lower() == ".cbz" else path.with_suffix(".cbz")


async def preview(db: AsyncSession, settings: PullboxSettings, sid: int, volume: int) -> Record:
    """Build an exact, reviewable plan for a fully assembled managed TPB."""
    plan = await db.scalar(select(TPBPlan).where(TPBPlan.series_id == sid))
    series = await db.get(Series, sid)
    book = next((b for b in plan.books if addressed(b, volume)), None) if plan else None
    if not series or not book or book["missing_extras"] or book["confidence"] == "estimated":
        raise ValueError("TPB boundaries or collection contents are incomplete")
    volume = book_key(book)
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
    # Cross-series issues are allowed only by their exact reviewed identity.
    # A source already committed to a different live TPB must not be retired twice.
    ids = {r["issue_id"] for r in book["issues"]}
    for active in await active_transfers(db):
        other = active["review"]
        if (other["series_id"], other["volume"]) != (sid, volume) and ids.intersection(
            item["ref"]["issue_id"] for item in other["sources"]
        ):
            raise ValueError("Issue already belongs to another published or pending TPB")
    prefs = await preferences(db)
    sources = []
    main_locations = set()
    for ref, entry in zip(book["issues"], manifest["issues"], strict=True):
        issue = await db.get(Issue, ref["issue_id"])
        if (
            not issue
            or issue.status != IssueStatus.OWNED
            or issue.manual_skip
            or entry.get("ref") != ref
            or not membership(manifest, issue)
        ):
            raise ValueError("Incomplete or mismatched issue requires manual review")
        rows = (
            await db.execute(
                select(LibraryFile, LibraryRoot)
                .join(LibraryRoot, LibraryRoot.id == LibraryFile.library_root_id)
                .where(LibraryFile.issue_id == issue.id)
            )
        ).all()
        own = await state(db, PREFIX + str(issue.id))
        park = own.get("park")
        if park:
            info = park["item"]
            if (
                rows
                or park["phase"] != "stored"
                or info["ref"] != identity(issue)
                or digest(info) != park["token"]
            ):
                raise ValueError("Private source changed")
            f = restored_file(info["file"])
            root = await db.get(LibraryRoot, info["root_id"])
        elif len(rows) == 1:
            f, root = rows[0]
        else:
            raise ValueError(f"Issue {issue.id} requires one individual source")
        if not root or not root.enabled or not root.allow_managed_writes:
            raise ValueError("Library root is disabled or read-only")
        referenced = f.storage_mode == LibraryFileStorageMode.REFERENCED
        if referenced:
            if not (prefs.in_place and prefs.replace_referenced):
                raise ValueError(
                    "Referenced files are protected; enable referenced TPB publication in settings"
                )
            # Only a complete reversible index authorizes replacing a reference.
            if not manifest.get("indexed"):
                raise ValueError("Rebuild this TPB before replacing referenced files")
        elif f.storage_mode != LibraryFileStorageMode.MANAGED:
            raise ValueError("Unsupported source storage mode")
        path = source_path(f.file_path, root.path)
        if not path.is_relative_to(Path(root.path)) or path.resolve() != path:
            raise ValueError("Unsafe library source")
        if issue.series_id == sid:
            main_locations.add((path.parent, root.id))
        sha = entry.get("source_sha256")
        if not sha or entry.get("source_name") != path.name:
            raise ValueError("Reassemble to establish the exact original source")
        source = path
        if park:
            source = safe(settings.data_dir / "tpb-recovery", own["original"]["path"])
            if path.exists() or info["sha256"] != sha:
                raise ValueError("Private source conflicts with public library")
        else:
            require_writable(path)
        if await asyncio.to_thread(checksum, source) != sha:
            raise ValueError(f"Issue {issue.id} changed since assembly")
        sources.append(
            dict(
                ref=identity(issue),
                file_id=-issue.id if park else f.id,
                root_id=root.id,
                **({"storage_mode": f.storage_mode.value} if referenced else {}),
                **({"parked": park["token"], "backup": str(source)} if park else {}),
                path=str(path),
                sha256=sha,
                size=entry["source_size"],
            )
        )
    if not sources or not main_locations:
        raise ValueError("TPB requires a managed source in the primary series")
    # A main-series file establishes the destination. If its issues span
    # folders, use the explicitly configured series folder only if it is one
    # of those verified locations. Never choose an Annual's folder by order.
    if len(main_locations) != 1:
        main_locations = {
            (folder, root) for folder, root in main_locations
            if series.path and folder == Path(series.path)
        }
    if len(main_locations) != 1:
        raise ValueError("Ambiguous primary series destination")
    parent, root_id = next(iter(main_locations))
    if len({s["path"] for s in sources}) != len(sources):
        raise ValueError("Duplicate source paths")
    # The journal reserves the exact path before it becomes visible.
    dest = safe(parent, archive_filename(book))
    if str(dest) in {s["path"] for s in sources} or await db.scalar(
        select(LibraryFile.id).where(LibraryFile.file_path == str(dest)).limit(1)
    ):
        raise ValueError("TPB destination conflicts with a registered issue")
    require_writable(dest)
    if dest.exists() and await asyncio.to_thread(checksum, dest) != manifest["sha256"]:
        raise ValueError("TPB destination already exists with different content")
    await check_recovery_root(db, settings)
    result = dict(
        series_id=sid,
        volume=volume,
        revision=plan.revision,
        manifest=build["manifest"],
        build_key=key,
        destination=str(dest),
        sha256=manifest["sha256"],
        sources=sources,
    )
    if any(Path(item["path"]).parent != parent or item["root_id"] != root_id
           or item["ref"]["series_id"] != sid for item in sources):
        # Preserve old journal/token format for existing same-folder transfers.
        result["destination_root_id"] = root_id
    if manifest.get("indexed"):
        # A CBR, CBT or CB7 will become a CBZ on disassembly. Do not retire
        # sources with known collisions at the future recovery locations.
        targets = set()
        for item in sources:
            source = Path(item["path"])
            target = rebuilt_path(source)
            if target in targets or target == dest:
                raise ValueError("Ambiguous CBZ restoration path")
            if target != source and (
                target.exists()
                or target.is_symlink()
                or await db.scalar(
                    select(LibraryFile.id).where(LibraryFile.file_path == str(target))
                )
            ):
                raise ValueError("CBZ restoration path already in use")
            targets.add(target)
        result["single_copy"] = True
    return {**result, "token": digest(result)}


async def check_recovery_root(db, settings):
    # Recovery stays outside every registered source root.
    recovery = safe(settings.data_dir, "tpb-recovery")
    for base in (await db.scalars(select(LibraryRoot.path))).all():
        source_root = Path(base).resolve()
        if recovery.is_relative_to(source_root) or source_root.is_relative_to(recovery):
            raise ValueError("Recovery and source roots must be disjoint")


def original_backup(settings, item: Record) -> Path:
    # Reuse exact copies even after a mode round trip or map revision.
    issue_id = item["ref"]["issue_id"]
    return safe(
        settings.data_dir,
        f"tpb-recovery/issues/{issue_id}/{item['sha256']}/{Path(item['path']).name}",
    )


def private_copy_key(item: Record) -> str:
    return "private-copy:" + digest([item["ref"], item["sha256"], Path(item["path"]).name])


async def stage(
    db: AsyncSession, settings: PullboxSettings, sid: int, volume: int, token: str
) -> Record:
    """Persist intent and publish a verified TPB before retiring any source.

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
    single = bool(review.get("single_copy"))
    if single and preexisting:
        raise ValueError("Cannot rely on a preexisting TPB as the only copy")
    await put(db, key, {"review": review, "phase": "prepared", "preexisting": preexisting})
    await db.commit()
    backups = []
    # Older maps without a complete index still use exact recovery copies.
    for item in [] if single else review["sources"]:
        path = Path(item["path"])
        if item.get("parked"):
            backup = Path(item["backup"])
        else:
            backup = original_backup(settings, item)
            await asyncio.to_thread(checked_copy, path, backup, item["sha256"])
        backups.append({"file_id": item["file_id"], "path": str(backup), "sha256": item["sha256"]})
    manifest = await valid_manifest(db, settings.data_dir, review["manifest"], {})
    if not manifest or manifest["sha256"] != review["sha256"]:
        raise ValueError("Assembly changed before publication")
    src = safe(manifest_root(settings.data_dir, manifest), manifest["archive"])
    dest = Path(review["destination"])
    await asyncio.to_thread(checked_copy, src, dest, review["sha256"])
    result = {
        "review": review,
        "phase": "staged",
        "backups": backups,
        "single_copy": single,
        "preexisting": preexisting,
    }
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
    if (
        not row
        or review.get("token") != token
        or digest({k: v for k, v in review.items() if k != "token"}) != token
    ):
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
        require_writable(path)
        path.unlink()
        sync_directory(path.parent)


async def published_location(db, review: Record) -> Path:
    """Never modify a path newly assigned to an issue or outside a managed root."""
    dest = Path(review["destination"])
    if dest.is_symlink() or dest.resolve() != dest:
        raise ValueError("Unsafe TPB destination")
    if await db.scalar(select(LibraryFile.id).where(LibraryFile.file_path == str(dest))):
        raise ValueError("TPB destination is now registered to a library file")
    anchor = review.get("destination_root_id")
    if anchor is None:
        # Compatibility with journals created before multi-series support.
        for item in review["sources"]:
            if (await checked_location(db, item)).parent != dest.parent:
                raise ValueError("Published TPB directory changed")
    else:
        # Validate every source independently, including its original root.
        # Only a primary-series source may establish the TPB destination.
        found = False
        for item in review["sources"]:
            path = await checked_location(db, item)
            if (item["ref"]["series_id"] == review["series_id"]
                and item["root_id"] == anchor and path.parent == dest.parent):
                found = True
        if not found:
            raise ValueError("Primary series publication directory changed")
    return dest


async def bind_publication(db, settings, token: str, key: str, dest: Path) -> None:
    """Commit the new read location before dropping the verified staging file."""
    manifest = await state(db, key)
    if await asyncio.to_thread(checksum, dest) != manifest["sha256"]:
        raise ValueError("Published file changed before staging cleanup")
    await put(db, key, {**manifest, "publication": token})
    await db.commit()
    for candidate in [key, *manifest.get("replaces", [])]:
        version = await state(db, candidate)
        if (
            not version.get("indexed")
            or version.get("build_key") != manifest["build_key"]
            or version.get("archive") != version["sha256"] + ".cbz"
            or (
                candidate != key
                and (
                    version.get("publication") or issue_content(version) != issue_content(manifest)
                )
            )
        ):
            continue
        # Content-addressed archives may be referenced by another build.
        if await db.scalar(
            select(TPBState.id)
            .where(
                TPBState.key != manifest["build_key"],
                TPBState.value["file"].as_string() == version["archive"],
            )
            .limit(1)
        ):
            continue
        src = safe(manifest_root(settings.data_dir, version), version["archive"])
        if src != dest:
            await asyncio.to_thread(remove_checked, src, version["sha256"])


async def retire_sources(db: AsyncSession, settings: PullboxSettings, token: str) -> Record:
    """Enroll ownership before removing files; restart from durable intent.

    Caller must serialize library writes and exclude scanner activity.
    """
    row = await journal(db, token)
    review = row["review"]
    if row["phase"] == "retired":
        return row
    if row["phase"] not in {"staged", "retiring"}:
        raise ValueError("Transfer is not staged")
    dest = await published_location(db, review)
    if await asyncio.to_thread(checksum, dest) != review["sha256"]:
        raise ValueError("Published TPB changed")
    manifest = await valid_manifest(db, settings.data_dir, review["manifest"], {})
    if not manifest or manifest["sha256"] != review["sha256"]:
        raise ValueError("Verified TPB is unavailable")
    backups = {b["file_id"]: b for b in row["backups"]}
    single = bool(review.get("single_copy"))
    if single:
        await asyncio.to_thread(verify_disassembly, dest, manifest)
    if row["phase"] == "staged":
        current = await preview(db, settings, review["series_id"], review["volume"])
        if current != review:
            raise ValueError("Transfer changed; review again")
        files, previous_ownership = [], {}
        for item in review["sources"]:
            f = await db.get(LibraryFile, item["file_id"])
            issue = await db.get(Issue, item["ref"]["issue_id"])
            if (f is None and not item.get("parked")) or issue is None:
                raise ValueError("Missing source association")
            backup = None if single else backups[item["file_id"]]
            if backup and await asyncio.to_thread(checksum, Path(backup["path"])) != item["sha256"]:
                raise ValueError("Recovery backup changed")
            own = await state(db, PREFIX + str(issue.id))
            if item.get("parked"):
                files.append(own["park"]["item"]["file"])
                previous_ownership[str(issue.id)] = own["park"]["previous"]
            else:
                files.append(file_record(f))
                previous_ownership[str(issue.id)] = own
            await register(
                db,
                settings.data_dir,
                issue,
                review["manifest"],
                original=backup,
                single_copy=single,
            )
        row = {
            **row,
            "phase": "retiring",
            "files": files,
            "previous_ownership": previous_ownership,
            "retired_ids": [],
        }
        await put(db, "transfer:" + token, row)
        await db.commit()
    for item in review["sources"]:
        path = await checked_location(db, item)
        issue = await db.get(Issue, item["ref"]["issue_id"])
        if not issue or identity(issue) != item["ref"] or issue.manual_skip:
            raise ValueError("Issue identity or monitoring changed")
        backup = None if single else backups[item["file_id"]]
        if backup and await asyncio.to_thread(checksum, Path(backup["path"])) != item["sha256"]:
            raise ValueError("Recovery backup changed")
        if await asyncio.to_thread(checksum, dest) != review["sha256"]:
            raise ValueError("Published TPB changed during retirement")
        f = await db.get(LibraryFile, item["file_id"])
        if item["file_id"] in row["retired_ids"]:
            if path.exists() or await db.scalar(
                select(LibraryFile.id).where(LibraryFile.issue_id == issue.id)
            ):
                raise ValueError("Retired source reappeared")
            continue
        if f is None and not item.get("parked") and path.exists():
            raise ValueError("Missing source association")
        if f is not None and (
            f.issue_id != issue.id
            or f.file_path != str(path)
            or f.library_root_id != item["root_id"]
            or f.storage_mode.value
            != item.get("storage_mode", LibraryFileStorageMode.MANAGED.value)
        ):
            raise ValueError("Source association changed")
        other = await db.scalar(
            select(LibraryFile.id)
            .where(LibraryFile.issue_id == issue.id, LibraryFile.id != item["file_id"])
            .limit(1)
        )
        if other:
            raise ValueError("New individual association requires review")
        if item.get("parked"):
            own_key = PREFIX + str(issue.id)
            own = await state(db, own_key)
            if path.exists() or own.get("park", {}).get("token") != item["parked"]:
                raise ValueError("Private issue changed during transfer")
            if single and (
                str(original_backup(settings, item)) != item["backup"]
                or item["backup"] != own["original"]["path"]
            ):
                raise ValueError("Private source location changed")
            drop = {"park", "original"} if single else {"park"}
            await put(db, own_key, {k: v for k, v in own.items() if k not in drop})
        else:
            await asyncio.to_thread(remove_checked, path, item["sha256"])
        if single:
            # A previous switch to Latest may have made the issue visible again.
            # Only retire a private copy that parking explicitly created.
            key = private_copy_key(item)
            marker = await db.scalar(select(TPBState).where(TPBState.key == key))
            if marker:
                private = original_backup(settings, item)
                if marker.value != {"path": str(private), "sha256": item["sha256"]}:
                    raise ValueError("Uncollected source changed")
                await asyncio.to_thread(remove_checked, private, item["sha256"])
                await db.delete(marker)
        if f is not None:
            await db.delete(f)
        issue.status = IssueStatus.OWNED
        row = {**row, "retired_ids": [*row["retired_ids"], item["file_id"]]}
        await put(db, "transfer:" + token, row)
        await db.commit()
    if single:
        await bind_publication(db, settings, token, review["manifest"], dest)
    row = {**row, "phase": "retired"}
    await put(db, "transfer:" + token, row)
    await put(db, "in-place-scan", {"pending": True})
    await db.commit()
    return row


async def restore_file(db, issue, item, original, backup, path, *, manifest=None):
    """SQLite may reuse a retired file ID. Never repurpose an unrelated row."""
    matches = (
        await db.scalars(
            select(LibraryFile).where(
                (LibraryFile.issue_id == issue.id) | (LibraryFile.file_path == str(path))
            )
        )
    ).all()
    if matches and (
        len(matches) != 1
        or matches[0].issue_id != issue.id
        or matches[0].file_path != str(path)
        or matches[0].library_root_id != item["root_id"]
        or matches[0].storage_mode != LibraryFileStorageMode.MANAGED
    ):
        raise ValueError("Restoration conflicts with existing library association")
    require_writable(path)
    if manifest:
        await asyncio.to_thread(recover_issue, backup, manifest, issue.id, destination=path)
        await asyncio.to_thread(sync_directory, path.parent)
        stat = path.stat()
        original = {
            **original,
            "file_name": path.name,
            "file_path": str(path),
            "file_modified_at": datetime.fromtimestamp(stat.st_mtime, UTC).isoformat(),
            "file_format": FileFormat.CBZ,
            "file_size": stat.st_size,
            "file_hash": await asyncio.to_thread(checksum, path),
            "source_signature": {},
            # Reconstructed CBZs are new Pullbox-managed files, not references
            # to the imported archive that was explicitly retired.
            "storage_mode": LibraryFileStorageMode.MANAGED,
            "has_comicinfo": next(
                e["comicinfo"] is not None
                for e in manifest["issues"]
                if e["ref"]["issue_id"] == issue.id
            ),
        }
    else:
        await asyncio.to_thread(checked_copy, backup, path, item["sha256"])
    if not matches:
        values = dict(original)
        if await db.get(LibraryFile, original["id"]) is not None:
            values.pop("id")
        db.add(restored_file(values))
    issue.status = IssueStatus.OWNED


async def restore_sources(db: AsyncSession, settings: PullboxSettings, token: str) -> Record:
    """Restore originals or reconstruct CBZs from a verified published index."""
    row = await journal(db, token)
    if row["phase"] == "restored":
        return row
    if row["phase"] not in {"retiring", "retired", "restoring"}:
        raise ValueError("Transfer has no retired sources")
    review = row["review"]
    if row.get("replacement_pending"):
        raise ValueError("Finish pending TPB replacement before restoring")
    backups = {b["file_id"]: b for b in row["backups"]}
    files = {f["issue_id"]: f for f in row["files"]}
    dest = await published_location(db, review)
    if not row["preexisting"] and dest.exists():
        require_writable(dest)
        if await asyncio.to_thread(checksum, dest) != row.get("current_sha256", review["sha256"]):
            raise ValueError("Published TPB changed; quarantine it before restoration")
    single = review.get("single_copy")
    manifest = None
    if single:
        if row["phase"] == "retiring":
            raise ValueError("Finish pending retirement before disassembling")
        if len(row.get("rebuilt", {})) < len(review["sources"]):
            current = row.get("current_manifest", review["manifest"])
            manifest = await valid_manifest(db, settings.data_dir, current, {})
            if not manifest or manifest.get("_published") != str(dest):
                raise ValueError("Cannot disassemble an unverified or missing TPB")
            await asyncio.to_thread(verify_disassembly, dest, manifest)
    row = {**row, "phase": "restoring"}
    await put(db, "transfer:" + token, row)
    await db.commit()
    for item in review["sources"]:
        path = await checked_location(db, item)
        issue = await db.get(Issue, item["ref"]["issue_id"])
        if not issue or identity(issue) != item["ref"] or issue.manual_skip:
            raise ValueError("Issue changed; manual restoration required")
        if single:
            path = rebuilt_path(path)
            if str(issue.id) in row.get("rebuilt", {}):
                continue
            await restore_file(
                db,
                issue,
                item,
                files[issue.id],
                manifest_root(settings.data_dir, manifest),
                path,
                manifest=manifest,
            )
            rebuilt = {
                **row.get("rebuilt", {}),
                str(issue.id): {
                    "path": str(path),
                    "sha256": await asyncio.to_thread(checksum, path),
                },
            }
            row = {**row, "rebuilt": rebuilt}
            await put(db, "transfer:" + token, row)
        else:
            backup = backups[item["file_id"]]
            await restore_file(db, issue, item, files[issue.id], Path(backup["path"]), path)
        # Remove only the enrollment created by this transfer; preserve any
        # unrelated TPB associations added in the meantime.
        own_key = PREFIX + str(issue.id)
        current = await state(db, own_key)
        previous = row["previous_ownership"].get(str(issue.id), {})
        keys = list(
            dict.fromkeys(
                [
                    *previous.get("manifests", []),
                    *(
                        k
                        for k in current.get("manifests", [])
                        if k not in {review["manifest"], *row.get("replacement_manifests", [])}
                    ),
                ]
            )
        )
        if keys or previous:
            await put(db, own_key, {**previous, "ref": identity(issue), "manifests": keys})
        else:
            own = await db.scalar(select(TPBState).where(TPBState.key == own_key))
            if own is not None:
                await db.delete(own)
        await db.commit()
    # Recheck the whole set, including issues committed before a crash.
    if single:
        for item in review["sources"]:
            issue_id = item["ref"]["issue_id"]
            saved = row["rebuilt"][str(issue_id)]
            file = await db.scalar(select(LibraryFile).where(LibraryFile.issue_id == issue_id))
            if (
                not file
                or file.file_path != saved["path"]
                or file.file_hash != saved["sha256"]
                or await asyncio.to_thread(checksum, Path(file.file_path)) != saved["sha256"]
            ):
                raise ValueError("Reconstructed issue changed before completion")
        await put(db, review["build_key"], {"disassembled": True, "status": "Issues restored"})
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
        (
            entry["ref"],
            entry["original_count"],
            entry["comicinfo"],
            [p["sha256"] for p in entry["pages"]],
        )
        for entry in manifest["issues"]
        if entry["complete"]
    ]


async def replacement_preview(
    db: AsyncSession, settings: PullboxSettings, row: Record
) -> Record | None:
    """Permit only a rebuilt artifact with identical complete issue content."""
    review = row["review"]
    if row["phase"] != "retired":
        return None
    plan = await db.scalar(select(TPBPlan).where(TPBPlan.series_id == review["series_id"]))
    book = next((b for b in plan.books if book_key(b) == review["volume"]), None) if plan else None
    if not book or build_key(review["series_id"], book) != review["build_key"]:
        raise ValueError("Boundaries changed; restore before replacing")
    build = await state(db, review["build_key"])
    current = row.get("current_manifest", review["manifest"])
    target = row.get("replacement_pending", {}).get("manifest") or build.get("manifest")
    dest = Path(review["destination"])
    expected = row.get("current_sha256", review["sha256"])
    if not dest.exists() and not row.get("preexisting"):
        if row.get("single_copy"):
            raise ValueError("Published TPB missing. Restore the CBZ from an external backup.")
        manifest = await valid_manifest(db, settings.data_dir, current, {})
        if not manifest or manifest["sha256"] != expected:
            raise ValueError("Missing TPB and no verified staged copy")
        return {
            "action": "repair",
            "volume": review["volume"],
            "token": review["token"],
            "manifest": current,
            "sha256": expected,
        }
    found = await asyncio.to_thread(checksum, dest)
    if found not in {expected, row.get("replacement_pending", {}).get("sha256")}:
        raise ValueError("Published TPB changed or corrupt; quarantine it before retrying")
    if not target or target == current:
        return None
    require_writable(dest)
    if row.get("preexisting"):
        raise ValueError("Preexisting destination requires manual replacement")
    pending = row.get("replacement_pending", {})
    if row.get("single_copy") and pending and found == pending["sha256"]:
        # Replacement was authorized and committed on disk before interruption.
        return {
            "action": "refresh",
            "volume": review["volume"],
            "token": review["token"],
            "manifest": pending["manifest"],
            "sha256": found,
        }
    if build.get("error") or build.get("queued"):
        raise ValueError("Wait for successful TPB rebuild")
    cache: dict[str, Record] = {}
    old = await valid_manifest(db, settings.data_dir, current, cache)
    new = await valid_manifest(db, settings.data_dir, target, cache)
    if (
        not old
        or not new
        or new.get("build_key") != review["build_key"]
        or len(old["issues"]) != len(new["issues"])
        or any(not i["complete"] for i in old["issues"] + new["issues"])
        or issue_content(old) != issue_content(new)
    ):
        raise ValueError("Rebuild changes issue content; restore before replacing")
    return {
        "action": "refresh",
        "volume": review["volume"],
        "token": review["token"],
        "manifest": target,
        "sha256": new["sha256"],
    }


def replace_verified(source: Path, dest: Path, old_sha: str, new_sha: str) -> None:
    require_writable(dest)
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
        sync_directory(dest.parent)
    if checksum(dest) != new_sha:
        raise ValueError("Published replacement verification failed")


async def refresh_published(db: AsyncSession, settings: PullboxSettings, action: Record) -> Record:
    """Replace artwork and metadata only when issue content remains identical."""
    token = action["token"]
    row = await journal(db, token)
    review = row["review"]
    dest = await published_location(db, review)
    if action["action"] == "repair":
        if not dest.exists():
            if await replacement_preview(db, settings, row) != action:
                raise ValueError("TPB repair preview changed")
            manifest = await valid_manifest(db, settings.data_dir, action["manifest"], {})
            src = safe(manifest_root(settings.data_dir, manifest), manifest["archive"])
            await asyncio.to_thread(checked_copy, src, dest, action["sha256"])
        if await asyncio.to_thread(checksum, dest) != action["sha256"]:
            raise ValueError("TPB changed during repair")
        await put(db, "in-place-scan", {"pending": True})
        await db.commit()
        return row
    if row.get("current_manifest", review["manifest"]) == action["manifest"]:
        return row
    if await replacement_preview(db, settings, row) != action:
        raise ValueError("TPB replacement preview changed")
    new = await valid_manifest(db, settings.data_dir, action["manifest"], {})
    if not new or new["sha256"] != action["sha256"]:
        raise ValueError("Cannot verify replacement")
    src = safe(manifest_root(settings.data_dir, new), new["archive"])
    replaced = await asyncio.to_thread(checksum, dest) == action["sha256"]
    if row.get("single_copy"):
        await asyncio.to_thread(verify_disassembly, dest if replaced else src, new)
    for item in review["sources"]:
        issue = await db.get(Issue, item["ref"]["issue_id"])
        if not issue or identity(issue) != item["ref"] or not membership(new, issue):
            raise ValueError("Issue identity changed")
        await register(db, settings.data_dir, issue, action["manifest"])
    row = {
        **row,
        "replacement_pending": {"manifest": action["manifest"], "sha256": action["sha256"]},
    }
    await put(db, "transfer:" + token, row)
    await db.commit()
    if not replaced:
        await asyncio.to_thread(
            replace_verified,
            src,
            dest,
            row.get("current_sha256", review["sha256"]),
            action["sha256"],
        )
    if row.get("single_copy"):
        await bind_publication(db, settings, token, action["manifest"], dest)
    row = {
        **row,
        "current_manifest": action["manifest"],
        "current_sha256": action["sha256"],
        "replacement_manifests": list(
            dict.fromkeys([*row.get("replacement_manifests", []), action["manifest"]])
        ),
    }
    row.pop("replacement_pending", None)
    await put(db, "transfer:" + token, row)
    await put(db, "in-place-scan", {"pending": True})
    await db.commit()
    return row
