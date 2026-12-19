"""Discover new TPB maps without touching existing books or library files.

A separate background lane uses the same strict resolver as manual imports.
The standard build worker binds future references and owns assembly/publication.
"""

from __future__ import annotations

import asyncio
import re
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
from .maps import Book, Draft, Ref, catalog, hydrate_pending, preferences, put, resolve, state

log = structlog.get_logger(__name__)
PREFIX = "boundary-discovery:"
DAY = 86400
RETRY = 3600


def key(sid: int) -> str:
    return PREFIX + str(sid)


def known_isbns(books: list[dict], previous: dict) -> list[str]:
    """Keep exact paperback ISBN hints even when the operator clears the map."""
    codes = [b.get("isbn", "") for b in reversed(books) if b.get("edition", "paperback") == "paperback"]
    codes.extend(previous.get("known_isbns", []))
    return list(dict.fromkeys(code for code in codes if code in sources.isbn_codes(code)))[:sources.MAX_HINTS]


async def remember_boundaries(db, sid: int, old_books: list[dict], new_books: list[dict]) -> None:
    # An automatic scan must continue to respect deliberate deletions. A manual
    # scan may restore them, using the previous ISBNs only as searchable hints.
    if not old_books and not new_books:
        return
    old = await state(db, key(sid))
    seen = set(old.get("seen", [])) | {b["volume"] for b in old_books + new_books}
    history = known_isbns(new_books, {"known_isbns": known_isbns(old_books, old)})
    await put(db, key(sid), {**old, "seen": sorted(seen), "known_isbns": history})


async def enqueue(db, sid: int) -> dict:
    old = await state(db, key(sid))
    if old.get("phase") in {"queued", "running"}:
        if not old.get("manual"):
            old = {**old, "manual": True}
            await put(db, key(sid), old)
        return old
    row = {**old, "phase": "queued", "manual": True, "status": "TPB discovery queued", "notices": [], "diagnostics": [], "proposals": []}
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
    if ref.get("series_name"):
        return ("external", sources.norm(ref["series_name"]), str(ref["number"]))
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


def overlap_details(book: dict, existing: list[dict]) -> list[str]:
    """Show the actual conflicting volumes and issue identities, not just a generic error."""
    conflicts = []
    for other in existing:
        if other["volume"] == book["volume"]:
            continue
        keys = ref_keys(other)
        labels = []
        for ref in book["issues"]:
            if keys & ref_keys({"issues": [ref]}):
                labels.append(f"{ref.get('series_name') or 'Issue'} #{ref['number']}" if ref.get("number")
                              else f"CV {ref.get('comicvine_id')}")
        if labels:
            conflicts.append(f"TPB {other['volume']}: " + ", ".join(labels))
    return conflicts


def informational(message: str) -> bool:
    return (message.startswith(("Wikipedia ", "Open Library unavailable", "Publisher title search unavailable",
                                "Catalog search time limit reached", "Catalog search limit reached",
                                "Collected-edition table used", "DC publisher contents unavailable",
                                "No matching ISBNs found", "No matching publisher paperback found"))
            or bool(re.match(r"^[\w.-]+\.[a-z]+: ", message)))


def public_report(report: dict, sid: int, books: list[dict], items: dict) -> dict:
    """The discovery badge is a live view; the stored scan is historical evidence.

    Reconcile even reports written by older releases. A hydrated or manually
    assigned annual must stop raising a warning without another network scan.
    """
    if not report or report.get("phase") in {"queued", "running", "paused"}:
        return report
    by_volume = {b["volume"]: b for b in books}
    notices, diagnostics, proposals = [], list(report.get("diagnostics", [])), []
    candidate_messages = set()
    for entry in report.get("proposals", []):
        old = by_volume.get(entry["book"]["volume"])
        candidate = hydrate_pending([entry["book"]], sid, items)[0]
        candidate_messages.add(entry["message"])
        if (old and compatible_existing(old, candidate) and old.get("confidence") != "estimated"
                and not overlap_details(old, books)):
            continue
        proposals.append({**entry, "book": candidate,
                          "conflicts": overlap_details(candidate, books)})
        notices.append(entry["message"])
    for message in report.get("notices", []):
        if message in candidate_messages:
            continue
        match = re.match(r"TPB (\d+): (.+) #(\d+) awaiting exact catalogue match;", message)
        if match:
            book = by_volume.get(int(match[1]))
            if not book or not any(r.get("series_name") and sources.norm(r["series_name"]) == sources.norm(match[2])
                                   and str(r.get("number")) == match[3] for r in book["issues"]):
                continue
        match = re.fullmatch(r"TPB (\d+): confirm the collected issues before assembly", message)
        if match:
            book = by_volume.get(int(match[1]))
            if not book or book.get("confidence") != "estimated":
                continue
        match = re.match(r"TPB (\d+): overlaps an existing TPB", message)
        if match:
            book = by_volume.get(int(match[1]))
            if book and not overlap_details(book, books):
                continue
        if informational(message) and report.get("phase") != "failed":
            diagnostics.append(message)
        else:
            notices.append(message)
    # Also include unresolved references from the live map, even if a later
    # automatic scan returned no new books.
    for book in books:
        for ref in book["issues"]:
            if ref.get("series_name") and ref.get("issue_id") is None:
                notices.append(f"TPB {book['volume']}: {ref['series_name']} #{ref['number']} "
                               "awaiting exact catalogue match; add the series or assign the issue in Boundaries")
    phase = report.get("phase")
    if phase in {"completed", "attention"} and not report.get("status", "").startswith("Map changed"):
        phase = "attention" if notices else "completed"
    status = report.get("status")
    if report.get("proposals") and not proposals and phase != "failed":
        status = "Suggested boundary corrections reviewed"
    return {**report, "phase": phase, "status": status, "notices": list(dict.fromkeys(notices)),
            "diagnostics": list(dict.fromkeys(diagnostics)), "proposals": proposals}


async def references(db, sid: int, series: str, product: sources.Product) -> list[Ref]:
    """Retain explicit external issue identities even before catalogue matching.

    The map resolver binds only a unique local series/issue; otherwise the
    named reference remains pending and cannot be assembled.
    """
    result = []
    for segment in product.segments:
        if sources.norm(segment.series) == sources.norm(series):
            result.extend(Ref(series_id=sid, number=str(n)) for n in segment.numbers)
        else:
            result.extend(Ref(series_name=segment.series, number=str(n)) for n in segment.numbers)
    if not result:
        raise ValueError("Contents are not an explicit complete issue list")
    return result


async def apply(db, sid: int, series, publisher: str, result: sources.SearchResult,
                initial: set[int], previous: dict, data_dir) -> dict:
    """Append only new authoritative candidates. Existing books are immutable here.

    Background discovery respects previously removed volumes. A deliberate
    manual rescan may restore them, but must still respect deletions made
    while the scan was running. Conflicts remain review-only.
    """
    plan = await db.scalar(select(TPBPlan).where(TPBPlan.series_id == sid))
    existing = list(plan.books) if plan else []
    by_volume = {b["volume"]: b for b in existing}
    seen = set(previous.get("seen", [])) | initial | set(by_volume)
    suppressed = initial if previous.get("manual") else seen
    notices = list(result.notices)
    proposals = []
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
    products = sources.apply_printed_errata(result.products, series.title, publisher, series.year_start)
    eligible = [p for p in products if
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
            verified = (p.official or p.printed_index) and (author_tied or anchored or p.run_confirmed)
            source_type = ("Published edition index (ISBN-checked)" if p.printed_index else
                           "Publisher/distributor paperback catalog" if p.official else "Community collected-edition table")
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
            old = by_volume[volume]
            if not compatible_existing(old, book) or (p.printed_index and old.get("confidence") == "estimated"):
                message = (f"TPB {volume}: {'published edition' if p.printed_index else 'official catalog'} "
                           f"differs from existing boundaries ({p.content[:160]}). Review suggested boundaries.")
                notices.append(message)
                if p.printed_index and old.get("isbn", "") in {"", book["isbn"]} and old.get("edition") == "paperback":
                    proposals.append({"book": book, "message": message})
            continue
        if volume in suppressed:
            continue
        if len(existing) + len(additions) >= 500 or total + len(book["issues"]) > 5000:
            notices.append("Series map limit reached")
            break
        if occupied & ref_keys(book):
            conflicts = overlap_details(book, existing + additions)
            message = f"TPB {volume}: overlaps an existing TPB ({'; '.join(conflicts)}); manual review required"
            notices.append(message)
            if p.printed_index:
                proposals.append({"book": book, "message": message})
            continue
        if p.printed_index:
            # The actual printed edition has known catalog errata. Require
            # explicit review even if no overlapping issues remain.
            message = f"TPB {volume}: published edition correction available; review suggested boundaries"
            notices.append(message)
            proposals.append({"book": book, "message": message})
            continue
        additions.append(book)
        occupied.update(ref_keys(book))
        seen.add(volume)
        total += len(book["issues"])
        for ref in book["issues"]:
            if ref.get("series_name"):
                notices.append(f"TPB {volume}: {ref['series_name']} #{ref['number']} "
                               "awaiting exact catalogue match; add the series or assign the issue in Boundaries")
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
               f"{len(proposals)} suggested boundary correction(s) to review" if proposals else
               "No new verified TPB editions found" if result.succeeded else
               "Catalog discovery unavailable; will retry")
    return dict(phase=phase, status=message, notices=list(dict.fromkeys(notices))[:50], proposals=proposals,
                added=len(additions), seen=sorted(seen),
                known_isbns=known_isbns(sorted(existing + additions, key=lambda b: b["volume"]), previous),
                checked=now,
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
        known = known_isbns(books, old) if requested else known_isbns(books, {})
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
                                  "status": "Searching official TPB catalogs", "notices": [], "diagnostics": [], "proposals": []})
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
