"""Reviewed, resumable batch conversions for one series under exclusive admission."""

from __future__ import annotations

from sqlalchemy import select

from pullbox.models.tpb import TPBPlan

from . import parking, transfer
from .maps import Record, book_key, digest, preferences, put, state
from .scan_guard import active_transfers


class StalePreviewError(ValueError):
    """Before creating a journal, inputs changed and must be reviewed again."""


async def preview(db, settings, sid: int, mode: str) -> Record:
    if mode not in {"legacy", "issues", "tpbs", "latest"}:
        raise ValueError("Unsupported in-place mode")
    plan = await db.scalar(select(TPBPlan).where(TPBPlan.series_id == sid))
    if not plan:
        raise ValueError("No TPB boundaries for this series")
    active = await active_transfers(db, sid)
    actions, blocked, waiting = [], [], []
    volumes = {book_key(b): b for b in plan.books}
    active_volumes = {r["review"]["volume"] for r in active}
    collected = set()
    # Reserve mapped issues of other plans from private parking while their
    # parent collection may still need the original individual archive.
    other_plans = (await db.scalars(select(TPBPlan).where(TPBPlan.series_id != sid))).all()
    externally_mapped = {
        r["issue_id"] for p in other_plans for b in p.books for r in b["issues"]
        if r["issue_id"] is not None
    }
    if mode in {"issues", "legacy"}:
        for row in active:
            r = row["review"]
            if row["phase"] not in {"retired", "retiring", "restoring"}:
                blocked.append(
                    {"volume": r["volume"], "reason": "Finish or cancel staged transfer first"}
                )
            else:
                collected.update(i["ref"]["issue_id"] for i in r["sources"])
                actions.append({"action": "restore", "volume": r["volume"], "token": r["token"]})
    else:
        for row in active:
            r = row["review"]
            if row["phase"] != "retired":
                blocked.append(
                    {"volume": r["volume"], "reason": "Resume individual transfer first"}
                )
            else:
                collected.update(i["ref"]["issue_id"] for i in r["sources"])
                try:
                    update = await transfer.replacement_preview(db, settings, row)
                    if update:
                        actions.append(update)
                except (ValueError, OSError) as exc:
                    blocked.append({"volume": r["volume"], "reason": str(exc)})
        for volume in sorted(volumes):
            if volume in active_volumes:
                continue
            try:
                review = await transfer.preview(db, settings, sid, volume)
            except (ValueError, OSError) as exc:
                waiting.append({"volume": volume, "reason": str(exc)})
                continue
            ids = {i["ref"]["issue_id"] for i in review["sources"]}
            if ids & collected:
                blocked.append({"volume": volume, "reason": "Overlapping TPB issue membership"})
                continue
            collected.update(ids)
            actions.append(
                {
                    "action": "convert",
                    "volume": volume,
                    "token": review["token"],
                    "destination": review["destination"],
                    "issue_count": len(review["sources"]),
                    **({"single_copy": True} if review.get("single_copy") else {}),
                }
            )
    actions.extend(await parking.actions(
        db, settings, sid, mode,
        collected | externally_mapped if mode == "tpbs" else collected, blocked
    ))
    result = {
        "series_id": sid,
        "mode": mode,
        "revision": plan.revision,
        "actions": actions,
        "blocked": blocked,
        "waiting": waiting,
    }
    return {**result, "token": digest(result)}


async def apply(db, settings, sid: int, mode: str, token: str, *, single=False) -> Record:
    """Apply a reviewed batch only under exclusive admission."""
    if not (await preferences(db)).enabled:
        raise ValueError("Enable TPB assembly first")
    key = "series-transfer:" + token
    row = await state(db, key)
    if row:
        review = row["review"]
        if review["series_id"] != sid or review["mode"] != mode or review["token"] != token:
            raise ValueError("Batch belongs to another series or mode")
        if digest({k: v for k, v in review.items() if k != "token"}) != token:
            raise ValueError("Invalid batch journal")
        if row["phase"] == "completed":
            # A completed request is idempotent, except when restoration has
            # recreated the same reviewed conversion as a new operation.
            current = await preview(db, settings, sid, mode)
            if current != review or not current["actions"]:
                return row
            row = {"review": review, "phase": "running", "done": []}
            await put(db, key, row)
            await db.commit()
        plan = await db.scalar(select(TPBPlan).where(TPBPlan.series_id == sid))
        if not plan or plan.revision != review["revision"]:
            raise ValueError("Boundaries changed during batch; manual recovery required")
    else:
        review = await preview(db, settings, sid, mode)
        if review["token"] != token:
            raise StalePreviewError("Batch preview changed; review again")
        if review["blocked"]:
            raise ValueError("Resolve blocked transfers before applying")
        row = {"review": review, "phase": "running", "done": []}
        await put(db, key, row)
        await db.commit()
    for i, item in enumerate(review["actions"]):
        if i in row["done"]:
            continue
        itoken = item["token"]
        if item["action"] in {"park", "unpark"}:
            await parking.apply(db, settings, sid, item)
        elif item["action"] == "restore":
            await transfer.restore_sources(db, settings, itoken)
        elif item["action"] in {"refresh", "repair"}:
            await transfer.refresh_published(db, settings, item)
        else:
            old = await state(db, "transfer:" + itoken)
            if old.get("phase") not in {"retiring", "retired"}:
                await transfer.stage(db, settings, sid, item["volume"], itoken)
            await transfer.retire_sources(db, settings, itoken)
        row = {**row, "done": [*row["done"], i]}
        await put(db, key, row)
        await db.commit()
        if single and len(row["done"]) < len(review["actions"]):
            return row
    row = {**row, "phase": "completed"}
    await put(db, key, row)
    await db.commit()
    return row
