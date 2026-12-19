"""Explicit offline conversion and restoration using the existing transfer journal."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from sqlalchemy import select

from pullbox.config import get_settings
from pullbox.database import dispose_engine, get_session_factory
from pullbox.models.direct_acquisition import DirectAcquisitionAttempt, DirectAcquisitionState
from pullbox.models.download import DownloadHistory, DownloadState
from pullbox.models.import_job import ImportJob, ImportJobStatus
from pullbox.models.tpb import TPBPlan
from pullbox.utilities.models import JobState, UtilityJob

from . import series_transfer, transfer
from .maintenance import runtime_lease
from .maps import addressed, book_key, preferences, state


async def require_idle(db) -> None:
    """Reject pending external acquisition or unfinished file-writing jobs."""
    if await db.scalar(
        select(ImportJob.id).where(ImportJob.status.not_in((
            ImportJobStatus.COMPLETED, ImportJobStatus.FAILED,
            ImportJobStatus.CANCELLED, ImportJobStatus.ROLLED_BACK,
        ))).limit(1)
    ):
        raise ValueError("Finish or cancel outstanding collection import jobs first")
    if await db.scalar(
        select(UtilityJob.id).where(UtilityJob.state.not_in((
            JobState.COMPLETED, JobState.FAILED, JobState.CANCELLED, JobState.ROLLED_BACK,
        ))).limit(1)
    ):
        raise ValueError("Finish or cancel outstanding utility jobs first")
    if await db.scalar(
        select(DirectAcquisitionAttempt.id).where(DirectAcquisitionAttempt.state.in_((
            DirectAcquisitionState.RESOLVING, DirectAcquisitionState.PLANNED,
            DirectAcquisitionState.QUEUED, DirectAcquisitionState.DOWNLOADING,
            DirectAcquisitionState.VALIDATING, DirectAcquisitionState.POST_PROCESSING,
            DirectAcquisitionState.RETRY_PENDING, DirectAcquisitionState.PAUSED,
        ))).limit(1)
    ):
        raise ValueError("Finish direct downloads first")
    if await db.scalar(
        select(DownloadHistory.id).where(DownloadHistory.state.in_((
            DownloadState.QUEUED, DownloadState.SENT, DownloadState.DOWNLOADING,
            DownloadState.FINALIZING, DownloadState.PAUSED, DownloadState.RETRY_PENDING,
            DownloadState.POST_PROCESSING,
        ))).limit(1)
    ):
        raise ValueError("Finish outstanding downloads first")
    if await db.scalar(
        select(DownloadHistory.id).where(
            DownloadHistory.state == DownloadState.COMPLETED,
            DownloadHistory.imported_at.is_(None),
        ).limit(1)
    ):
        raise ValueError("Finish completed downloads awaiting import first")


async def execute(db, settings, args):
    await require_idle(db)
    if args.command == "preview-series":
        return await series_transfer.preview(db, settings, args.series, args.mode)
    if args.command == "sync-series":
        return await series_transfer.apply(db, settings, args.series, args.mode, args.token)
    if args.command == "preview":
        return await transfer.preview(db, settings, args.series, args.volume)
    if args.command == "convert":
        if not (await preferences(db)).enabled:
            raise ValueError("Enable TPB assembly first")
        token = args.token
        old = await state(db, "transfer:" + token)
        if old:
            row = await transfer.journal(db, token)
            review = row["review"]
            if review["series_id"] != args.series:
                raise ValueError("Transfer belongs to another series or volume")
            if review["volume"] != args.volume:
                plan = await db.scalar(select(TPBPlan).where(TPBPlan.series_id == args.series))
                if not plan or not any(
                    addressed(b, args.volume) and book_key(b) == review["volume"] for b in plan.books
                ):
                    raise ValueError("Transfer belongs to another series or volume")
            if row["phase"] in {"retiring", "retired"}:
                return await transfer.retire_sources(db, settings, token)
        await transfer.stage(db, settings, args.series, args.volume, token)
        return await transfer.retire_sources(db, settings, token)
    return await transfer.restore_sources(db, settings, args.token)


async def run(settings, args):
    factory = get_session_factory()
    try:
        async with factory() as db:
            return await execute(db, settings, args)
    finally:
        await dispose_engine()


def main() -> None:
    parser = argparse.ArgumentParser(description="Offline TPB maintenance; stop Pullbox first.")
    parser.add_argument("--offline", action="store_true", required=True,
                        help="Confirm all application instances and external library writers are stopped.")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("preview", "convert"):
        sub = commands.add_parser(name)
        sub.add_argument("series", type=int)
        sub.add_argument("volume", type=int)
        if name == "convert":
            sub.add_argument("token")
    for name in ("preview-series", "sync-series"):
        sub = commands.add_parser(name)
        sub.add_argument("series", type=int)
        sub.add_argument("mode", choices=("legacy", "issues", "tpbs", "latest"))
        if name == "sync-series":
            sub.add_argument("token")
    restore = commands.add_parser("restore")
    restore.add_argument("token")
    args = parser.parse_args()
    settings = get_settings()
    # Never silently create a new database or run migrations in offline mode.
    if not settings.db_url.startswith("sqlite+aiosqlite:////"):
        parser.error("Offline TPB conversion currently supports an existing local SQLite database")
    db_path = Path(settings.db_url.split(":///", 1)[1].split("?", 1)[0])
    if not db_path.is_file():
        parser.error("Existing SQLite database not found")
    try:
        with runtime_lease(settings.data_dir, exclusive=True):
            result = asyncio.run(run(settings, args))
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (ValueError, OSError, RuntimeError) as exc:
        parser.exit(1, f"TPB maintenance: {exc}\n")


if __name__ == "__main__":
    main()
