"""Discover new TPB maps without touching existing books or library files.

A separate background lane uses the same strict resolver as manual imports.
The standard build worker binds future references and owns assembly/publication.
"""

from __future__ import annotations

import asyncio
import time
from contextlib import suppress

import structlog
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.exc import StaleDataError

from pullbox.models.creator import Creator, IssueCreator
from pullbox.models.issue import Issue, IssueType
from pullbox.models.publisher import Publisher
from pullbox.models.series import Series, SeriesType
from pullbox.models.tpb import TPBPlan, TPBState

from . import discovery_sources as sources
from .maps import Book, Draft, Ref, catalog, preferences, put, resolve, state

log = structlog.get_logger(__name__)
PREFIX = "boundary-discovery:"
DAY = 86400
RETRY = 3600


def key(sid: int) -> str:
    return PREFIX + str(sid)


async def enqueue(db, sid: int) -> dict:
    old = await state(db, key(sid))
    if old.get("phase") in {"queued", "running"}:
        if not old.get("manual"):
            old = {**old, "manual": True}
            await put(db, key(sid), old)
        return old
    row = {**old, "phase": "queued", "manual": True, "status": "TPB discovery queued", "notices": []}
    await put(db, key(sid), row)
    return row


def select_target(rows, records, automatic: bool, now: float) -> int | None:
    """Explicit requests first. Daily checks oldest first; new series are due immediately."""
    for sid, monitored in rows:
        record = records.get(sid, {})
        if record.get("phase") in {"queued", "running"} and record.get("manual"):
            return sid
    for sid, monitored in rows:
        record = records.get(sid, {})
        if record.get("phase") in {"queued", "running"} and automatic and monitored:
            return sid
    if not automatic:
        return None
    due = [sid for sid, monitored in rows if monitored and
           records.get(sid, {}).get("next", 0) <= now]
    return min(due, key=lambda sid: (records.get(sid, {}).get("next", 0), sid), default=None)


def identity(ref: dict) -> tuple:
    if ref.get("series_id") is not None and ref.get("number") is not None:
        return ("number", ref["series_id"], str(ref["number"]))
    if ref.get("comicvine_id") is not None:
        return ("cv", ref["comicvine_id"])
    return ("id", ref.get("issue_id"))


def ref_keys(book: dict) -> set[tuple]:
    keys = set()
    for ref in book["issues"]:
        keys.add(identity(ref))
        if ref.get("comicvine_id") is not None:
            keys.add(("cv", ref["comicvine_id"]))
        if ref.get("issue_id") is not None:
            keys.add(("id", ref["issue_id"]))
    return keys


def candidate_groups(products: list[sources.Product]):
    groups: dict[int, list[sources.Product]] = {}
    for p in products:
        group = groups.setdefault(p.volume, [])
        if p not in group:
            group.append(p)
    return groups


def compatible_existing(old: dict, new: dict) -> bool:
    return (sources.norm(old["title"]) == sources.norm(new["title"])
            and old.get("isbn", "") in {"", new["isbn"]}
            and [identity(r) for r in old["issues"]] == [identity(r) for r in new["issues"]])


async def references(db, sid: int, series: str, product: sources.Product) -> list[Ref]:
    """Resolve only exact known crossover identities. Pending main-series numbers
    are supported by maps.resolve and hydrated as issues reach the catalogue.
    """
    result = []
    for segment in product.segments:
        if sources.norm(segment.series) == sources.norm(series):
            result.extend(Ref(series_id=sid, number=str(n)) for n in segment.numbers)
            continue
        # Use an exact normalized name. Never silently choose a different run or
        # fabricate a cross-series reference when its issue is not yet catalogued.
        rows = (await db.execute(select(Series.id, Series.title))).all()
        matches = [i for i, name in rows if sources.norm(name) == sources.norm(segment.series)]
        if len(matches) != 1:
            raise ValueError(f"Crossover series {segment.series!r} is missing or ambiguous")
        for n in segment.numbers:
            items = (await db.scalars(select(Issue).where(
                Issue.series_id == matches[0], Issue.issue_number_text == str(n),
                Issue.issue_type.in_([IssueType.ISSUE, IssueType.ANNUAL,
                                     IssueType.SPECIAL, IssueType.ONE_SHOT]),
            ))).all()
            if len(items) != 1:
                raise ValueError(f"Crossover {segment.series} #{n} needs an exact catalogue match")
            i = items[0]
            result.append(Ref(issue_id=i.id, comicvine_id=i.comicvine_id,
                              series_id=i.series_id, number=i.issue_number_text))
    if not result:
        raise ValueError("Contents are not an explicit complete issue list")
    return result


async def apply(db, sid: int, series, publisher: str, result: sources.SearchResult,
                initial: set[int], previous: dict, data_dir) -> dict:
    """Append only new authoritative candidates. Existing books are immutable here.

    ``seen`` also prevents silently resurrecting a previously removed volume.
    Conflicts are surfaced in the shelf for operator review.
    """
    plan = await db.scalar(select(TPBPlan).where(TPBPlan.series_id == sid))
    existing = list(plan.books) if plan else []
    by_volume = {b["volume"]: b for b in existing}
    seen = set(previous.get("seen", [])) | initial | set(by_volume)
    notices = list(result.notices)
    additions = []
    occupied = set().union(*(ref_keys(b) for b in existing))
    total = sum(len(b["issues"]) for b in existing)
    # An exact match with a previously verified/operator-curated edition anchors
    # the series run even if there is no matching Wikipedia article.
    anchored = result.run_identified or any(
        b.get("confidence") in {"manual", "verified"}
        and b.get("isbn") and b["isbn"] == p.isbn
        and b["volume"] == p.volume and sources.norm(b["title"]) == sources.norm(p.title)
        for b in existing for p in result.products
    )
    eligible = [p for p in result.products if
                (not series.year_start or p.published.year >= series.year_start) and
                (not series.year_end or p.published.year <= series.year_end + 3)]
    # The author and an early first volume explicitly collecting issue #1
    # establish a run; a recent reprint alone is not enough.
    author_anchor = bool(series.year_start and any(
        p.official and p.volume == 1 and p.published.year <= series.year_start + 2
        and sources.author_matches(p.author, result.writers)
        and any(sources.norm(seg.series) == sources.norm(series.title) and 1 in seg.numbers
                for seg in p.segments)
        for p in eligible
    ))
    for volume, options in sorted(candidate_groups(eligible).items()):
        # The first-issue writer discriminates same-title runs. An author match
        # is stronger than a generic ISBN hit; mismatched authors are never
        # automatically verified just because another TPB matched.
        if result.writers:
            matched = [p for p in options if p.official and sources.author_matches(p.author, result.writers)]
            if matched:
                options = matched
            elif any(p.official and p.author for p in options):
                notices.append(f"TPB {volume}: publisher author differs from this series; review required")
                continue
        # Multiple distinct editions/contents of the same volume are ambiguous.
        distinct = {(p.isbn, sources.norm(p.title),
                     tuple((sources.norm(seg.series), seg.numbers) for seg in p.segments),
                     p.published) for p in options}
        if len(distinct) != 1:
            notices.append(f"TPB {volume}: conflicting editions; manual review required")
            continue
        p = options[0]
        if series.year_start and p.published.year < series.year_start:
            continue
        if series.year_end and p.published.year > series.year_end + 3:
            # Reprints of older runs cannot establish the numbering of this run.
            continue
        try:
            refs = await references(db, sid, series.title, p)
            author_tied = author_anchor and sources.author_matches(p.author, result.writers)
            verified = p.official and (author_tied or anchored)
            source_type = "Publisher/distributor paperback catalog" if p.official else "Community collected-edition table"
            b = Book(volume=volume, title=p.title, isbn=p.isbn, publisher=publisher,
                     published=p.published, publisher_cover=p.cover,
                     confidence="verified" if verified else "estimated",
                     evidence=(f"{source_type}: {p.source}; "
                               f"contents: {p.content}. " + ("Series run matched." if verified else
                               "Review before assembly; official edition or series run not confirmed.")),
                     issues=refs)
            items = await catalog(db, sid, refs, data_dir=data_dir)
            book = resolve(Draft(books=[b]), sid, items)[0]
        except (ValueError, TypeError) as exc:
            notices.append(f"TPB {volume} {p.title}: {str(exc)[:180]}; {p.content[:200]} ({p.source})")
            continue
        if volume in by_volume:
            if not compatible_existing(by_volume[volume], book):
                notices.append(f"TPB {volume}: official catalog differs from existing boundaries "
                               f"({p.content[:160]}). Existing map retained; review manually.")
            continue
        if volume in seen:
            continue
        if len(existing) + len(additions) >= 500 or total + len(book["issues"]) > 5000:
            notices.append("Series map limit reached")
            break
        if occupied & ref_keys(book):
            notices.append(f"TPB {volume}: overlaps an existing TPB; manual review required")
            continue
        additions.append(book)
        occupied.update(ref_keys(book))
        seen.add(volume)
        total += len(book["issues"])
        if book["confidence"] == "estimated":
            notices.append(f"TPB {volume}: confirm the collected issues before assembly")
    if additions:
        if plan is None:
            plan = TPBPlan(series_id=sid, revision=0, mode=None, books=[])
        plan.books = sorted(existing + additions, key=lambda b: b["volume"])
        db.add(plan)
    now = time.time()
    phase = "attention" if notices else "completed"
    if not result.succeeded:
        phase = "failed"
    message = (f"{len(additions)} new TPB(s) discovered" if additions else
               "No new verified TPB editions found" if result.succeeded else
               "Catalog discovery unavailable; will retry")
    return dict(phase=phase, status=message, notices=list(dict.fromkeys(notices))[:30],
                added=len(additions), seen=sorted(seen), checked=now,
                next=now + (DAY if result.succeeded else RETRY))


async def one(factory, settings, sid: int, signals) -> None:
    async with factory() as db:
        prefs = await preferences(db)
        series = await db.get(Series, sid)
        if not prefs.enabled or not series or series.series_type != SeriesType.STANDARD:
            return
        old = await state(db, key(sid))
        requested = bool(old.get("manual") and old.get("phase") in {"queued", "running"})
        if not requested and not (prefs.discover_boundaries and series.monitored):
            return
        publisher = await db.scalar(select(Publisher.name).where(Publisher.id == series.publisher_id))
        plan = await db.scalar(select(TPBPlan).where(TPBPlan.series_id == sid))
        books = list(plan.books) if plan else []
        initial = {b["volume"] for b in books}
        identity_before = (series.title, series.year_start, series.publisher_id, series.series_type)
        known = [b["isbn"] for b in reversed(books) if b.get("isbn")]
        # Match the writer of the first issue (or earliest catalogued issue)
        # using already stored metadata, with no external credentials.
        writer_rows = (await db.execute(select(Creator.name, Issue.issue_number)
            .join(IssueCreator, IssueCreator.creator_id == Creator.id)
            .join(Issue, Issue.id == IssueCreator.issue_id)
            .where(Issue.series_id == sid, Issue.issue_type == IssueType.ISSUE,
                   Issue.issue_number >= 1, Issue.issue_number <= 3,
                   func.lower(IssueCreator.role).in_(["writer", "script", "story"]))
            .order_by(Issue.issue_number, Creator.name))).all()
        writers = tuple(dict.fromkeys(name for name, number in writer_rows
                                      if number == writer_rows[0][1])) if writer_rows else ()
        await put(db, key(sid), {**old, "phase": "running", "manual": requested,
                                  "status": "Searching official TPB catalogs", "notices": []})
        await db.commit()
    if publisher:
        try:
            result = await asyncio.wait_for(sources.search(identity_before[0], publisher,
                                                          identity_before[1], known, writers), timeout=180)
        except (TimeoutError, ValueError, OSError):
            result = sources.SearchResult([], False, ["Catalog search timed out or failed"], False)
    else:
        result = sources.SearchResult([], False, ["Series publisher is unknown; review metadata"], False)
    async with factory() as db:
        series = await db.get(Series, sid)
        prefs = await preferences(db)
        if not series:
            return
        current = await state(db, key(sid))
        if (not prefs.enabled or (not current.get("manual") and (not prefs.discover_boundaries or not series.monitored))
                or identity_before != (series.title, series.year_start, series.publisher_id, series.series_type)):
            await put(db, key(sid), {**current, "phase": "paused", "status": "Discovery paused; settings or series changed"})
            await db.commit()
            return
        try:
            report = await apply(db, sid, series, publisher or "", result, initial, current,
                                 settings.data_dir)
            await put(db, key(sid), report)
            await db.commit()
        except (IntegrityError, StaleDataError):
            await db.rollback()
            # A concurrent manual edit wins; retry using the new map later.
            current = await state(db, key(sid))
            await put(db, key(sid), {**current, "phase": "attention",
                                     "status": "Map changed during discovery; retrying later",
                                     "next": time.time() + 60})
            await db.commit()
            return
    if report["added"]:
        for signal in signals:
            signal.set()


async def next_target(factory) -> int | None:
    async with factory() as db:
        prefs = await preferences(db)
        if not prefs.enabled:
            return None
        rows = (await db.execute(select(Series.id, Series.monitored).where(
            Series.series_type == SeriesType.STANDARD).order_by(Series.id))).all()
        records = {int(k.removeprefix(PREFIX)): value for k, value in (await db.execute(
            select(TPBState.key, TPBState.value).where(TPBState.key.startswith(PREFIX)))).all()
            if k.removeprefix(PREFIX).isdigit()}
        paused = False
        for sid, monitored in rows:
            old = records.get(sid, {})
            if (old.get("phase") in {"queued", "running"} and not old.get("manual")
                    and not (prefs.discover_boundaries and monitored)):
                records[sid] = {**old, "phase": "paused", "status": "Automatic discovery paused"}
                await put(db, key(sid), records[sid])
                paused = True
        if paused:
            await db.commit()
        return select_target(rows, records, prefs.discover_boundaries, time.time())


async def run(factory, settings, wakeup: asyncio.Event, signals) -> None:
    """Independent, serial network lane: no acquisition/assembly requests wait on it."""
    wakeup.set()
    while True:
        with suppress(TimeoutError):
            await asyncio.wait_for(wakeup.wait(), timeout=60)
        wakeup.clear()
        sid = None
        try:
            sid = await next_target(factory)
            if sid is not None:
                await one(factory, settings, sid, signals)
        except Exception:
            log.exception("tpb_boundary_discovery_failed", series_id=sid)
            if sid is not None:
                try:
                    async with factory() as db:
                        old = await state(db, key(sid))
                        await put(db, key(sid), {**old, "phase": "failed", "status": "Discovery failed; will retry",
                                                 "next": time.time() + RETRY})
                        await db.commit()
                except Exception:
                    log.exception("tpb_boundary_discovery_status_failed", series_id=sid)
        # Limit work on large libraries, and allow other metadata operations to run.
        if sid is not None:
            await asyncio.sleep(5)
            wakeup.set()
