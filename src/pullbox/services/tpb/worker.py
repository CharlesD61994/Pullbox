"""Persistent intents and bounded reconciliation after imports and restarts."""

import asyncio
import logging
import time

from sqlalchemy import select
from sqlalchemy.orm.exc import StaleDataError

from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.library import LibraryFile, LibraryRoot
from pullbox.models.series import Series
from pullbox.models.tpb import TPBPlan, TPBState

from .archive import assemble, stamp
from .covers import discover
from .maps import build_key, digest, edition_key, matches, preferences, put, state
from .publication import source_path, sync_reader

log = logging.getLogger(__name__)
progress: dict[str, int] = {}
VERIFIED = {
    "Official cover verified",
    "Existing cover verified",
    "Existing cover manually approved",
}


async def snapshot(db, book):
    refs = book["issues"]
    rows = await db.execute(
        select(Issue, Series.title, LibraryFile, LibraryRoot.path)
        .select_from(Issue)
        .join(Series)
        .join(LibraryFile, LibraryFile.issue_id == Issue.id)
        .join(LibraryRoot)
        .where(
            Issue.id.in_([r["issue_id"] for r in refs]),
            LibraryRoot.enabled.is_(True),
            Issue.status == IssueStatus.OWNED,
        )
    )
    by_id = {}
    for i, name, f, base in rows:
        if i.id in by_id:
            raise ValueError(f"Multiple sources for issue {i.id}")
        by_id[i.id] = (i, name, f, base)
    paths = []
    labels = []
    for ref in refs:
        if ref["issue_id"] not in by_id:
            raise ValueError("Required issue unavailable")
        i, name, f, base = by_id[ref["issue_id"]]
        if not matches(
            ref,
            dict(
                issue_id=i.id,
                series_id=i.series_id,
                number=i.issue_number_text,
                comicvine_id=i.comicvine_id,
            ),
        ):
            raise ValueError("Issue identity changed. Review boundaries.")
        paths.append(source_path(f.file_path, base))
        labels.append(
            f"{name} #{i.issue_number_text}" + (f" [CV {i.comicvine_id}]" if i.comicvine_id else "")
        )
    return paths, labels


async def work(factory, settings, sid, series, b, lane):
    key = edition_key(sid, b) if lane == "cover" else build_key(sid, b)
    async with factory() as db:
        prefs = await preferences(db)
        if not prefs.enabled:
            return
        root = settings.data_dir / prefs.staging
        row = await db.get(TPBState, key)
        old = row.value if row else {}
        if lane == "cover":
            if not old.get("queued") and not (
                prefs.discover
                and (
                    not old
                    or (
                        prefs.retry
                        and not old.get("file")
                        and time.time() > old.get("next", 0)
                        and old.get("tries", 0) < 4
                    )
                )
            ):
                return
            if not old.get("url") and not any(
                b[k] for k in ("collection_cv", "isbn", "publisher_cover")
            ):
                return
            await db.commit()
            result = await discover(factory, root, series, b, old.get("url", ""))
            if old.get("file") and (
                not result.get("file") or (old.get("status") in VERIFIED and not old.get("url"))
            ):
                result = {**old, "last_search": result["status"]}
                result.pop("url", None)
                result.pop("queued", None)
            else:
                result.update(
                    staging=prefs.staging, tries=old.get("tries", 0) + 1, next=time.time() + 86400
                )
        else:
            if b["confidence"] == "estimated":
                return
            art = await state(db, edition_key(sid, b))
            cover = (
                art["file"]
                if prefs.embed
                and (prefs.apply or art.get("explicit"))
                and art.get("status") in VERIFIED
                else ""
            )
            changed = old.get("file") and old.get("cover") != cover
            if not (prefs.automatic or old.get("queued") or changed):
                return
            signature = None
            try:
                paths, labels = await snapshot(db, b)
                await db.commit()
                stats = await asyncio.to_thread(lambda: [stamp(p) for p in paths])
                signature = digest(
                    [
                        series,
                        labels,
                        stats,
                        cover,
                        prefs.preserve,
                        prefs.verify_pages,
                        prefs.staging,
                    ]
                )
                if not old.get("queued") and old.get("signature") == signature:
                    return
                if cover and art["staging"] != prefs.staging:
                    raise ValueError("Cover belongs to another staging directory")
                progress[key] = 0
                name = await asyncio.to_thread(
                    assemble,
                    root,
                    series,
                    b,
                    paths,
                    labels,
                    cover,
                    prefs,
                    lambda i: progress.update({key: i}),
                )
                result = dict(
                    file=name,
                    signature=signature,
                    staging=prefs.staging,
                    cover=cover,
                    status="Local TPB · extras missing"
                    if b["missing_extras"]
                    else "Locally assembled",
                )
            except Exception as exc:
                result = {
                    **old,
                    "queued": False,
                    "signature": signature,
                    "status": str(exc)[:200] or "Assembly failed",
                    "error": True,
                }
            finally:
                progress.pop(key, None)
        if row:
            row.value = result
        else:
            if await db.get(TPBState, key):
                return
            db.add(TPBState(key=key, value=result))
        await db.commit()


async def cycle(factory, settings, lane):
    async with factory() as db:
        prefs = await preferences(db)
        if not prefs.enabled:
            return
        plans = (await db.execute(select(TPBPlan, Series.title).join(Series))).all()
    for plan, series in plans:
        for book in plan.books:
            try:
                await work(factory, settings, plan.series_id, series, book, lane)
            except StaleDataError:
                continue
            except Exception:
                log.exception("TPB work failed for series %s", plan.series_id)
    if lane == "build" and settings.tpb_reader_root:
        try:
            await sync_reader(factory, prefs, settings)
            report = {"status": "Reader synchronized"}
        except Exception as exc:
            report = {"status": "Publication failed: " + str(exc)[:180]}
        async with factory() as db:
            await put(db, "publication", report)
            await db.commit()


async def run(factory, settings, lane, wakeup):
    while True:
        try:
            await asyncio.wait_for(wakeup.wait(), timeout=30 if lane == "build" else 90)
        except TimeoutError:
            pass
        wakeup.clear()
        try:
            await cycle(factory, settings, lane)
        except Exception:
            log.exception("TPB %s reconciliation failed", lane)
