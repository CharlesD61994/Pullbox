"""Durable in-place publication for the single local writer and offline recovery."""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path

import structlog
from sqlalchemy import select

from pullbox.config import get_settings
from pullbox.core.library_admission import finish_before_release, library
from pullbox.database import dispose_engine, get_session_factory
from pullbox.models.tpb import TPBPlan

from . import series_transfer
from .maintenance import online_available, runtime_lease
from .maintenance_cli import require_idle
from .maps import Record, book_key, book_label, preferences, put, state

KEY = "automatic-transfer"
SUPERVISED = "PULLBOX_TPB_SUPERVISED"
log = structlog.get_logger(__name__)


async def queue(db, settings, wakeup=None) -> bool:
    """Durably queue a batch after assembly; do not write library files here."""
    prefs = await preferences(db)
    if not prefs.enabled or not prefs.in_place or settings.tpb_reader_root:
        return False
    old = await state(db, KEY)
    if old.get("phase") == "blocked":
        # A failed batch is never retried blindly. Operator review
        # and explicit settings save are required to clear this latch.
        return False
    if old.get("phase") == "deferred" and old.get("retry_after", 0) > time.time():
        return False
    try:
        await require_idle(db)
    except ValueError as exc:
        if not old.get("reviews") or old.get("phase") not in {"queued", "running", "deferred"}:
            report = {"phase": "waiting", "status": str(exc)}
            if old != report:
                await put(db, KEY, report)
                await db.commit()
        if wakeup:
            asyncio.get_running_loop().call_later(30, wakeup.set)
        return False
    if old.get("phase") in {"queued", "running", "deferred"} and old.get("reviews"):
        return True
    reviews, problems, waiting = [], [], []
    volume_reasons = {}
    plans = (await db.scalars(select(TPBPlan).order_by(TPBPlan.series_id))).all()
    for plan in plans:
        mode = plan.mode or prefs.mode
        review = await series_transfer.preview(db, settings, plan.series_id, mode)
        problems.extend(f"Series {plan.series_id}: {item['reason']}" for item in review["blocked"])
        labels = {book_key(b): book_label(b) for b in plan.books}
        waiting.extend(f"Series {plan.series_id} {labels.get(item['volume'], 'TPB')}: {item['reason']}"
                       for item in review["waiting"])
        reasons = {
            str(item["volume"]): item["reason"]
            for item in [*review["waiting"], *review["blocked"]]
            if item.get("volume") is not None
        }
        if reasons:
            volume_reasons[str(plan.series_id)] = reasons
        if review["actions"] and not review["blocked"]:
            reviews.append(review)
    if not reviews:
        if problems or waiting or old.get("phase") in {"attention", "waiting"} or old.get("volume_reasons"):
            result = (
                {"phase": "attention", "status": problems[0], "problems": problems}
                if problems else
                {"phase": "waiting", "status": waiting[0], "waiting": waiting}
                if waiting else {"phase": "completed", "status": "In-place library synchronized"}
            )
            if volume_reasons:
                result["volume_reasons"] = volume_reasons
            if old != result:
                await put(db, KEY, result)
                await db.commit()
        return False
    await put(
        db,
        KEY,
        {
            "phase": "queued",
            "reviews": reviews,
            "done": [],
            "problems": problems,
            "volume_reasons": volume_reasons,
            "status": "Verified transfers queued for background publication",
        },
    )
    await db.commit()
    return True


async def apply_pending(db, settings, *, single=False) -> Record:
    """Require exclusive admission, then recheck persistent jobs in a fresh session."""
    row = await state(db, KEY)
    if row.get("phase") not in {"queued", "running", "deferred"}:
        return row
    prefs = await preferences(db)
    if not prefs.enabled or not prefs.in_place or settings.tpb_reader_root:
        row = {
            **row,
            "phase": "blocked",
            "status": "In-place publication disabled; review pending work",
        }
        await put(db, KEY, row)
        await db.commit()
        return row
    try:
        await require_idle(db)
    except ValueError as exc:
        row = {**row, "phase": "deferred", "retry_after": time.time() + 30, "status": str(exc)}
        await put(db, KEY, row)
        await db.commit()
        return row
    row = {**row, "phase": "running", "status": "Publishing TPBs in the background"}
    await put(db, KEY, row)
    await db.commit()
    try:
        for index, review in enumerate(row["reviews"]):
            if index in row["done"]:
                continue
            plan = await db.scalar(select(TPBPlan).where(TPBPlan.series_id == review["series_id"]))
            if (
                not plan
                or (plan.mode or prefs.mode) != review["mode"]
                or plan.revision != review["revision"]
            ):
                # Between complete actions the operator can change modes. A new
                # preview will include any work already committed.
                row = {"phase": "review", "status": "Publication settings changed. Rechecking."}
                await put(db, KEY, row)
                await db.commit()
                return row
            batch = await series_transfer.apply(
                db, settings, review["series_id"], review["mode"], review["token"], single=single
            )
            if batch["phase"] != "completed":
                return row
            row = {**row, "done": [*row["done"], index]}
            await put(db, KEY, row)
            await db.commit()
            if single and len(row["done"]) < len(row["reviews"]):
                return row
    except series_transfer.StalePreviewError:
        await db.rollback()
        row = {"phase": "review", "status": "Library changed. Rechecking eligible TPBs."}
    except Exception as exc:
        await db.rollback()
        row = {**row, "phase": "blocked", "status": "Transfer paused: " + str(exc)[:180]}
        log.exception("automatic_tpb_transfer_failed")
    else:
        if row.get("problems"):
            row = {**row, "phase": "attention", "status": row["problems"][0]}
        else:
            row = {**row, "phase": "completed", "status": "In-place library synchronized"}
    await put(db, KEY, row)
    await db.commit()
    return row


async def _apply_one(factory, settings):
    async with factory() as db:
        return await apply_pending(db, settings, single=True)


async def reconcile(factory, settings, wakeup=None, *, resume_only=False) -> None:
    """Yield between actions. No network calls, queued jobs or nested upgrades."""
    if not online_available(settings):
        return
    async with factory() as db:
        old = await state(db, KEY)
        if resume_only:
            ready = old.get("phase") in {"queued", "running", "deferred"} and (
                old.get("retry_after", 0) <= time.time()
            )
        else:
            ready = await queue(db, settings, wakeup)
    while ready:
        with library.try_publish() as admitted:
            if not admitted:
                if wakeup:
                    asyncio.get_running_loop().call_later(10, wakeup.set)
                return
            row = await finish_before_release(_apply_one(factory, settings))
        if row.get("phase") != "running":
            if wakeup and row.get("phase") == "deferred":
                asyncio.get_running_loop().call_later(30, wakeup.set)
            elif wakeup and row.get("phase") == "review":
                wakeup.set()
            return
        # Allow waiting requests to acquire ordinary admission first.
        await asyncio.sleep(0)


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
