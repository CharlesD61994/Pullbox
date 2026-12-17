"""Opt-in supervised TPB conversion. No source removal in a live server.

The online worker records reviewed work and requests a graceful server exit.
The Docker supervisor waits for process exit, then runs the conversion under
the exclusive maintenance lease before starting a new server.
"""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Callable
from pathlib import Path

import structlog
from sqlalchemy import select

from pullbox.config import get_settings
from pullbox.database import dispose_engine, get_session_factory
from pullbox.models.tpb import TPBPlan

from . import series_transfer
from .maintenance import runtime_lease
from .maintenance_cli import require_idle
from .maps import Record, preferences, put, state

KEY = "automatic-transfer"
EXIT_CODE = 43
SUPERVISED = "PULLBOX_TPB_SUPERVISED"
log = structlog.get_logger(__name__)
_restart: Callable[[], None] | None = None


def set_restart_callback(callback: Callable[[], None] | None) -> None:
    global _restart
    _restart = callback


def available() -> bool:
    return _restart is not None and os.environ.get(SUPERVISED) == "1"


async def queue(db, settings) -> bool:
    """Durably queue a batch after assembly; do not write library files here."""
    prefs = await preferences(db)
    if not prefs.enabled or not prefs.in_place or settings.tpb_reader_root:
        return False
    old = await state(db, KEY)
    if old.get("phase") == "blocked":
        # A failed batch is never retried in a restart loop. Operator review
        # and explicit settings save are required to clear this latch.
        return False
    if old.get("phase") == "deferred" and old.get("retry_after", 0) > time.time():
        return False
    try:
        await require_idle(db)
    except ValueError:
        return False
    if old.get("phase") in {"queued", "running", "deferred"} and old.get("reviews"):
        return True
    reviews = []
    plans = (await db.scalars(select(TPBPlan).order_by(TPBPlan.series_id))).all()
    for plan in plans:
        mode = plan.mode or prefs.mode
        review = await series_transfer.preview(db, settings, plan.series_id, mode)
        if review["actions"] and not review["blocked"]:
            reviews.append(review)
    if not reviews:
        return False
    await put(db, KEY, {"phase": "queued", "reviews": reviews, "done": [],
                        "status": "Verified conversions queued for supervised maintenance"})
    await db.commit()
    return True


async def apply_pending(db, settings) -> Record:
    """Run only under the exclusive process lease, after the web server exits."""
    row = await state(db, KEY)
    if row.get("phase") not in {"queued", "running", "deferred"}:
        return row
    prefs = await preferences(db)
    if not prefs.enabled or not prefs.in_place or settings.tpb_reader_root:
        row = {**row, "phase": "blocked", "status": "In-place publication disabled; review pending work"}
        await put(db, KEY, row)
        await db.commit()
        return row
    try:
        await require_idle(db)
    except ValueError as exc:
        row = {**row, "phase": "deferred", "retry_after": time.time() + 300, "status": str(exc)}
        await put(db, KEY, row)
        await db.commit()
        return row
    row = {**row, "phase": "running", "status": "Exclusive TPB maintenance in progress"}
    await put(db, KEY, row)
    await db.commit()
    try:
        for index, review in enumerate(row["reviews"]):
            if index in row["done"]:
                continue
            plan = await db.scalar(select(TPBPlan).where(TPBPlan.series_id == review["series_id"]))
            if plan is None or (plan.mode or prefs.mode) != review["mode"]:
                raise ValueError("Publication mode changed; review queued conversion")
            await series_transfer.apply(
                db, settings, review["series_id"], review["mode"], review["token"]
            )
            row = {**row, "done": [*row["done"], index]}
            await put(db, KEY, row)
            await db.commit()
    except Exception as exc:
        await db.rollback()
        row = {**row, "phase": "blocked", "status": "Transfer paused: " + str(exc)[:180]}
        log.exception("automatic_tpb_transfer_failed")
    else:
        row = {**row, "phase": "completed", "status": "In-place library synchronized"}
    await put(db, KEY, row)
    await db.commit()
    return row


async def reconcile(factory, settings) -> None:
    if not available():
        return
    async with factory() as db:
        ready = await queue(db, settings)
    if ready and _restart is not None:
        _restart()


async def run_offline(settings):
    try:
        async with get_session_factory()() as db:
            return await apply_pending(db, settings)
    finally:
        await dispose_engine()


def main() -> None:
    settings = get_settings()
    if os.environ.get(SUPERVISED) != "1":
        raise SystemExit("Automatic TPB maintenance requires the Docker supervisor")
    if not settings.db_url.startswith("sqlite+aiosqlite:////"):
        raise SystemExit("Automatic TPB maintenance requires local SQLite")
    db = Path(settings.db_url.split(":///", 1)[1].split("?", 1)[0])
    if not db.is_file():
        raise SystemExit("Existing SQLite database not found")
    with runtime_lease(settings.data_dir, exclusive=True):
        asyncio.run(run_offline(settings))


if __name__ == "__main__":
    main()
