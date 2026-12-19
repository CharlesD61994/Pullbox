"""Discover TPB maps and reconcile exact issue references without modifying files.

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
from .catalog_scan import statement
from .maps import (
    Book,
    Draft,
    Ref,
    book_key,
    book_label,
    build_key,
    catalog,
    digest,
    hydrate_pending,
    preferences,
    put,
    reading_order,
    reconcile_map,
    resolve,
    slot,
    stable_id,
    state,
)
from .series_identity import is_parent, split_title

log = structlog.get_logger(__name__)
PREFIX = "boundary-discovery:"
DAY = 86400
RETRY = 3600


def key(sid: int) -> str:
    return PREFIX + str(sid)


def known_isbns(books: list[dict], previous: dict) -> list[str]:
    """Keep exact paperback ISBN hints even when the operator clears the map."""
    codes = [
        b.get("isbn", "") for b in reversed(books) if b.get("edition", "paperback") == "paperback"
    ]
    codes.extend(previous.get("known_isbns", []))
    return list(dict.fromkeys(code for code in codes if code in sources.isbn_codes(code)))


async def remember_boundaries(db, sid: int, old_books: list[dict], new_books: list[dict]) -> None:
    # An automatic scan must continue to respect deliberate deletions. A manual
    # scan may restore them, using the previous ISBNs only as searchable hints.
    if not old_books and not new_books:
        return
    old = await state(db, key(sid))
    seen = set(old.get("seen", [])) | {slot(b) for b in old_books + new_books}
    history = known_isbns(new_books, {"known_isbns": known_isbns(old_books, old)})
    seen_ids = set(old.get("seen_ids", [])) | {
        stable_id(b["isbn"]) for b in old_books + new_books if b.get("isbn")
    }
    before = {slot(b): b for b in old_books}
    managed = {
        str(slot(b)): old["managed"][str(slot(b))]
        for b in new_books
        if b == before.get(slot(b)) and str(slot(b)) in old.get("managed", {})
    }
    removed = set(before) - {slot(b) for b in new_books}
    protected = (
        set(old.get("during_scan", [])) | removed
        if old.get("phase") in {"queued", "running"}
        else set()
    )
    if old.get("phase") in {"queued", "running"}:
        protected.update(stable_id(before[k]["isbn"]) for k in removed if before[k].get("isbn"))
    await put(
        db,
        key(sid),
        {
            **old,
            "seen": sorted(seen),
            "seen_ids": sorted(seen_ids),
            "known_isbns": history,
            "during_scan": sorted(protected),
            "managed": managed,
        },
    )


async def enqueue(db, sid: int) -> dict:
    old = await state(db, key(sid))
    if old.get("phase") in {"queued", "running"}:
        if not old.get("manual"):
            old = {**old, "manual": True}
            await put(db, key(sid), old)
        return old
    row = {
        **old,
        "phase": "queued",
        "manual": True,
        "during_scan": [],
        "status": "TPB discovery queued",
        "notices": [],
        "diagnostics": [],
        "proposals": [],
    }
    await put(db, key(sid), row)
    return row


def select_target(rows, records, automatic: bool, now: float) -> int | None:
    """Explicit requests first. Daily checks oldest first; new series are due immediately."""
    for sid, _monitored in rows:
        record = records.get(sid, {})
        if (
            record.get("phase") in {"queued", "running"}
            and record.get("manual")
            and record.get("resume_at", 0) <= now
        ):
            return sid
    for sid, monitored in rows:
        record = records.get(sid, {})
        if (
            record.get("phase") in {"queued", "running"}
            and automatic
            and monitored
            and record.get("resume_at", 0) <= now
        ):
            return sid
    if not automatic:
        return None
    due = [
        sid
        for sid, monitored in rows
        if monitored
        and records.get(sid, {}).get("next", 0) <= now
        and records.get(sid, {}).get("resume_at", 0) <= now
    ]
    return min(due, key=lambda sid: (records.get(sid, {}).get("next", 0), sid), default=None)


def identity(ref: dict) -> tuple:
    if ref.get("issue_id") is not None:
        return ("id", ref["issue_id"])
    if ref.get("comicvine_id") is not None:
        return ("cv", ref["comicvine_id"])
    if ref.get("series_name"):
        return ("external", sources.norm(ref["series_name"]), str(ref["number"]))
    if ref.get("series_id") is not None and ref.get("number") is not None:
        return ("number", ref["series_id"], str(ref["number"]))
    return ("id", ref.get("issue_id"))


def ref_keys(book: dict) -> set[tuple]:
    keys = set()
    for ref in book["issues"]:
        keys.add(identity(ref))
        if ref.get("series_id") and ref.get("number") is not None:
            keys.add(("number", ref["series_id"], str(ref["number"])))
        if ref.get("comicvine_id") is not None:
            keys.add(("cv", ref["comicvine_id"]))
        if ref.get("issue_id") is not None:
            keys.add(("id", ref["issue_id"]))
    return keys


def candidate_groups(products: list[sources.Product], known: dict[str, int]):
    groups: dict[int, list[sources.Product]] = {}
    for p in products:
        # Prefer the durable edition identity, even if a later solicitation
        # supplies a different ordinal. Old numbered maps keep their slot.
        key = known.get(p.isbn) or p.volume or stable_id(p.isbn)
        group = groups.setdefault(key, [])
        if p not in group:
            group.append(p)
    return groups


def compatible_existing(old: dict, new: dict) -> bool:
    return (
        sources.norm(old["title"]) == sources.norm(new["title"])
        and old.get("isbn", "") in {"", new["isbn"]}
        and [identity(r) for r in old["issues"]] == [identity(r) for r in new["issues"]]
    )


def overlap_details(book: dict, existing: list[dict]) -> list[str]:
    """Show the actual conflicting volumes and issue identities, not just a generic error."""
    conflicts = []
    for other in existing:
        if slot(other) == slot(book):
            continue
        keys = ref_keys(other)
        labels = []
        for ref in book["issues"]:
            if keys & ref_keys({"issues": [ref]}):
                labels.append(
                    f"{ref.get('series_name') or 'Issue'} #{ref['number']}"
                    if ref.get("number")
                    else f"CV {ref.get('comicvine_id')}"
                )
        if labels:
            conflicts.append(f"{book_label(other)}: " + ", ".join(labels))
    return conflicts


def informational(message: str) -> bool:
    return message.startswith(
        (
            "Wikipedia ",
            "Open Library unavailable",
            "Publisher title search unavailable",
            "Catalog search time limit reached",
            "Catalog search limit reached",
            "Collected-edition table used",
            "DC publisher contents unavailable",
            "No matching ISBNs found",
            "No matching publisher paperback found",
        )
    ) or bool(re.match(r"^[\w.-]+\.[a-z]+: ", message))


def public_report(report: dict, sid: int, books: list[dict], items: dict) -> dict:
    """The discovery badge is a live view; the stored scan is historical evidence.

    Reconcile even reports written by older releases. A hydrated or manually
    assigned annual must stop raising a warning without another network scan.
    """
    if not report or report.get("phase") in {"queued", "running", "paused"}:
        return report
    by_volume = {slot(b): b for b in books}
    notices, diagnostics, proposals = [], list(report.get("diagnostics", [])), []
    candidate_messages = set()
    for entry in report.get("proposals", []):
        old = by_volume.get(slot(entry["book"]))
        candidate = hydrate_pending([entry["book"]], sid, items)[0]
        candidate_messages.add(entry["message"])
        if rejected_candidate(entry["book"], report):
            continue
        if (
            old
            and compatible_existing(old, candidate)
            and old.get("confidence") != "estimated"
            and not overlap_details(old, books)
        ):
            continue
        proposals.append(
            {**entry, "id": proposal_id(entry["book"]), "book": candidate,
             "existing": bool(old), "conflicts": overlap_details(candidate, books)}
        )
    for message in report.get("notices", []):
        if message in candidate_messages:
            continue
        match = re.match(r"TPB (\d+): (.+) #(\d+) awaiting exact catalogue match;", message)
        if match:
            book = by_volume.get(int(match[1]))
            if not book or not any(
                r.get("series_name")
                and sources.norm(r["series_name"]) == sources.norm(match[2])
                and str(r.get("number")) == match[3]
                for r in book["issues"]
            ):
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
        legacy = re.match(
            r"TPB (\d+): (?:publisher author differs|conflicting editions|official catalog differs|published edition differs)",
            message,
        )
        if legacy and (old := by_volume.get(int(legacy[1]))) and old.get("confidence") == "manual":
            continue
        if informational(message) and report.get("phase") != "failed":
            diagnostics.append(message)
        else:
            notices.append(message)
    # Also include unresolved references from the live map, even if a later
    # automatic scan returned no new books.
    for book in books:
        if book.get("volume") is None and book["confidence"] == "estimated":
            notices.append(f"{book_label(book)}: confirm the collected issues before assembly")
        for ref in book["issues"]:
            if ref.get("series_name") and ref.get("issue_id") is None:
                notices.append(
                    f"{book_label(book)}: {ref['series_name']} #{ref['number']} "
                    "awaiting exact catalogue match; add the series or assign the issue in Boundaries"
                )
    phase = report.get("phase")
    if phase in {"completed", "attention"} and not report.get("status", "").startswith(
        "Map changed"
    ):
        phase = "attention" if notices else "partial" if report.get("incomplete") else "completed"
    status = report.get("status")
    if phase == "completed" and any(
        str(n).startswith("Catalog search") and "limit reached" in n for n in diagnostics
    ):
        phase = "partial"
        status = "Earlier search reached a limit. Run discovery again to continue."
    if proposals and phase != "failed":
        status = f"{report.get('added', 0)} new TPB(s) · {len(proposals)} suggestion(s) to review"
        if report.get("incomplete"):
            status += " · partial scan"
    elif report.get("proposals") and phase != "failed":
        status = "Suggested boundaries reviewed"
    unmapped = [u for u in report.get("unmapped", []) if slot(u) not in by_volume]
    if phase == "partial" and notices:
        phase = "attention"
    return {
        **report,
        "phase": phase,
        "status": status,
        "unmapped": unmapped,
        "notices": list(dict.fromkeys(notices)),
        "diagnostics": list(dict.fromkeys(diagnostics)),
        "proposals": proposals,
    }


async def references(db, sid: int, series: str, product: sources.Product) -> list[Ref]:
    """Retain explicit external issue identities even before catalogue matching.

    The map resolver binds only a unique local series/issue; otherwise the
    named reference remains pending and cannot be assembled.
    """
    parent = await db.get(Series, sid)
    result = []
    primary = False
    for segment in product.segments:
        if is_parent(segment.series, parent):
            primary = True
            result.extend(Ref(series_id=sid, number=str(n)) for n in segment.numbers)
        else:
            result.extend(Ref(series_name=segment.series, number=str(n)) for n in segment.numbers)
    if not result or not primary:
        raise ValueError("Contents do not identify this series run")
    return result


async def match_local_snapshot(db, sid, books, items, data_dir):
    """Only catalog exact, missing issues of confirmed books. No network or grabs."""
    from pullbox.services.catalog.reader import get_catalog_reader

    from .acquisition import resolve_pending

    if not get_catalog_reader().available:
        return books
    changed = False
    for book in books:
        if book["confidence"] != "verified":
            continue
        for ref in book["issues"]:
            if ref["issue_id"] is not None:
                continue
            try:
                async with db.begin_nested():
                    await resolve_pending(db, sid, ref, offline_only=True, items=items)
                changed = True
            except (ValueError, IntegrityError):
                # Ambiguous, forthcoming or missing snapshot. A live lookup
                # remains available from the user's issue action.
                continue
    if not changed:
        return books
    refreshed = await catalog(
        db, sid, [Ref(**r) for b in books for r in b["issues"]], data_dir=data_dir
    )
    return await reconcile_map(db, sid, books, refreshed)


def edition_fingerprint(book):
    # Pending catalogue IDs can be filled by the worker between scans.
    # Manual edits explicitly drop this ownership marker at save time.
    return digest({**book, "issues": [r["number"] for r in book["issues"]]})


def proposal_id(book: dict) -> str:
    """A decision is about the edition's stated contents, not hydrated local IDs."""
    evidence = book.get("evidence", "")
    contents = evidence.split("; contents: ", 1)[-1].split(". Series run matched", 1)[0]
    contents = contents.split(". Review before assembly", 1)[0]
    return digest([book.get("isbn"), book.get("volume"), sources.norm(book["title"]), sources.norm(contents)])


def rejected_candidate(book: dict, report: dict) -> bool:
    rejected = report.get("rejected", [])
    return proposal_id(book) in rejected or (
        bool(book.get("isbn")) and "isbn:" + book["isbn"] in rejected
    )


def merge_reading_order(existing: list[dict], additions: list[dict], sid: int, items: dict) -> list[dict]:
    """The saved array is the reading order. Never reorder existing books.

    Insert new trades chronologically when the existing order is chronological;
    otherwise append in chronological order so a custom order stays intact.
    """
    order = lambda b: reading_order(b, sid, items)
    if existing != sorted(existing, key=order):
        return existing + sorted(additions, key=order)
    return sorted(existing + additions, key=order)


async def apply(
    db,
    sid: int,
    series,
    publisher: str,
    result: sources.SearchResult,
    initial: set[int],
    previous: dict,
    data_dir,
) -> dict:
    """Add verified editions and hydrate exact pending references only.

    Background discovery respects previously removed volumes. A deliberate
    manual rescan may restore them, but must still respect deletions made
    while the scan was running. Conflicts remain review-only.
    """
    plan = await db.scalar(select(TPBPlan).where(TPBPlan.series_id == sid))
    existing = list(plan.books) if plan else []
    managed = dict(previous.get("managed", {}))
    products = [p for p in result.products if sources.publisher_match(p.publisher, publisher)]
    # Resolve the entire candidate set against one catalogue snapshot. Never
    # run a full series/file query for every candidate.
    all_refs = [Ref(**r) for b in existing for r in b["issues"]]
    related = {
        seg.series for p in products for seg in p.segments if not is_parent(seg.series, series)
    }
    items = await catalog(
        db,
        sid,
        all_refs + [Ref(series_name=name, number="1") for name in related if 0 < len(name) <= 230],
        data_dir=data_dir,
    )
    repaired = await reconcile_map(db, sid, existing, items)
    changed = repaired != existing
    if changed:
        existing = repaired
    by_volume = {slot(b): b for b in existing}
    known = {b["isbn"]: slot(b) for b in existing if b.get("isbn")}
    seen_ids = set(previous.get("seen_ids", [])) | {stable_id(code) for code in known}
    seen = set(previous.get("seen", [])) | initial | set(by_volume)
    suppressed = (
        (initial | set(previous.get("during_scan", [])))
        if previous.get("manual")
        else seen | seen_ids
    )
    notices = []
    diagnostics = list(result.notices)
    unmapped = []
    proposals = []
    additions = []
    contested = set()
    occupied = set().union(*(ref_keys(b) for b in existing))
    total = sum(len(b["issues"]) for b in existing)
    # Legacy search providers may only expose an exact-run flag. For the
    # paginated provider, evidence must belong to the candidate ISBN.
    anchored = result.evidence is None and (
        result.run_identified
        or any(
            b.get("confidence") in {"manual", "verified"}
            and b.get("isbn")
            and b["isbn"] == p.isbn
            and slot(b) == p.volume
            and sources.norm(b["title"]) == sources.norm(p.title)
            for b in existing
            for p in result.products
        )
    )

    # Numbering may continue across dozens of creative teams (e.g. a
    # four-digit first issue in a new paperback line). Check credits of the
    # cited issues, not just the series debut. Require a matching writer,
    # exact regular number, known date and plausible first-print window.
    credits = {}
    if any(p.author and p.official for p in products):
        rows = await db.execute(
            select(Issue.issue_number_text, Issue.store_date, Issue.release_date, Creator.name)
            .join(IssueCreator, IssueCreator.issue_id == Issue.id)
            .join(Creator, Creator.id == IssueCreator.creator_id)
            .where(
                Issue.series_id == sid,
                Issue.issue_type == IssueType.ISSUE,
                func.lower(IssueCreator.role).in_(["writer", "script", "story"]),
            )
        )
        for number, store, released, writer in rows:
            if store or released:
                credits.setdefault(number, []).append((store or released, writer))

    def credit_tied(p):
        return any(
            0 <= (p.published - issued).days <= 3 * 366
            and sources.author_matches(p.author, (writer,))
            for segment in p.segments
            if is_parent(segment.series, series)
            for n in segment.numbers
            for issued, writer in credits.get(str(n), ())
        )

    def year_tied(p):
        return bool(
            series.year_start
            and any(
                is_parent(seg.series, series) and split_title(seg.series).year == series.year_start
                for seg in p.segments
            )
        )

    def contradicts(p):
        return any(
            sources.primary_segment(series.title, seg.series)
            and split_title(seg.series).year
            and series.year_start
            and split_title(seg.series).year != series.year_start
            for seg in p.segments
        )

    eligible = [
        p
        for p in products
        if not contradicts(p)
        and "isbn:" + p.isbn not in previous.get("rejected", [])
        and (not series.year_start or p.published.year >= series.year_start)
        and (not series.year_end or p.published.year <= series.year_end + 3)
    ]
    # The author and an early first volume explicitly collecting issue #1
    # establish a run; a recent reprint alone is not enough.
    author_anchor = bool(
        series.year_start
        and any(
            p.official
            and p.volume == 1
            and p.published.year <= series.year_start + 2
            and sources.author_matches(p.author, result.writers)
            and any(is_parent(seg.series, series) and 1 in seg.numbers for seg in p.segments)
            for p in eligible
        )
    )
    # A single ISBN cannot describe two different collections. Do not allow
    # disagreeing providers to introduce a numbered and a standalone copy.
    ordinals = {}
    for p in eligible:
        ordinals.setdefault(p.isbn, set()).add(p.volume)
    conflicts = {code for code, numbers in ordinals.items() if len(numbers) > 1}
    for code in sorted(conflicts):
        diagnostics.append(f"ISBN {code}: conflicting volume statements; look up exact ISBN or add manually")
    eligible = [
        p
        for p in eligible
        if p.isbn not in conflicts and (p.isbn in known or stable_id(p.isbn) not in suppressed)
    ]
    # A crossover may be returned by every participating series' search.
    # Check other plans once, without loading their complete issue lists.
    elsewhere = {}
    crossovers = {
        p.isbn
        for p in eligible
        if p.isbn not in known
        and (p.volume is None or any(not is_parent(s.series, series) for s in p.segments))
    }
    if crossovers:
        entries = func.json_each(TPBPlan.books).table_valued("value", joins_implicitly=True)
        code = func.json_extract(entries.c.value, "$.isbn")
        rows = await db.execute(
            select(code, TPBPlan.series_id)
            .select_from(TPBPlan, entries)
            .where(TPBPlan.series_id != sid, code.in_(crossovers))
            .order_by(TPBPlan.series_id)
        )
        for isbn, owner in rows:
            elsewhere.setdefault(isbn, owner)
        for isbn, owner in elsewhere.items():
            diagnostics.append(f"ISBN {isbn}: already mapped in series {owner}")
        eligible = [p for p in eligible if p.isbn not in elsewhere]

    def priority(entry):
        key, candidates = entry
        # Give the original publisher edition first choice over later
        # reprints with the same contents, regardless of response order.
        return (
            key > 999999,
            not any(c.official for c in candidates),
            min(c.published for c in candidates) if key > 999999 else None,
            key,
        )

    for volume, options in sorted(candidate_groups(eligible, known).items(), key=priority):
        label = f"TPB {options[0].volume}" if options[0].volume else options[0].title
        if volume in suppressed and volume not in by_volume:
            continue

        # A writer can change mid-run. An exact run/edition beats a writer
        # heuristic; an unrelated author alone does not erase a volume.
        def tied(p, volume=volume):
            origins = (result.evidence or {}).get("hints", {}).get(p.isbn, [])
            return bool(
                year_tied(p)
                or credit_tied(p)
                or p.run_confirmed
                or "Run table" in origins
                or any(
                    b.get("isbn") == p.isbn
                    and slot(b) == volume
                    and b.get("confidence") != "estimated"
                    for b in existing
                )
            )

        strong = [p for p in options if tied(p)]
        author_options = [p for p in options if sources.author_matches(p.author, result.writers)]
        if not strong and not author_options and result.writers and all(p.author for p in options):
            # No run evidence and all credited creators disagree. Do not
            # silently import a later reprint of a different run.
            diagnostics.append(f"{label}: no matching author or run evidence")
            continue
        # Rank editions, not individual descriptions. A matching author on
        # one mirror must not hide a conflicting statement for the same ISBN.
        preferred = {p.isbn for p in strong or author_options or options}
        options = [p for p in options if p.isbn in preferred]
        options = sorted(
            options,
            key=lambda p: (
                not p.official,
                not p.run_confirmed,
                -int(bool(p.segments)),
                p.isbn,
                p.source,
            ),
        )
        distinct = {
            (
                p.isbn,
                sources.norm(p.title),
                statement(p, series.title, series.year_start),
                p.published,
            )
            for p in options
        }
        if len(distinct) != 1:
            diagnostics.append(f"{label}: conflicting editions; look up exact ISBN or add manually")
            continue
        p = options[0]
        if p.volume is None and not tied(p) and re.search(
            r"\b(?:dc finest|epic collection|complete collection|book (?:one|two|three)|"
            r"\d{4} edition|by .+ book)\b", p.title, re.I
        ):
            diagnostics.append(f"{label}: archival collection without exact run evidence")
            continue
        if series.year_start and p.published.year < series.year_start:
            continue
        if series.year_end and p.published.year > series.year_end + 3:
            # Reprints of older runs cannot establish the numbering of this run.
            continue
        if not p.segments:
            if (p.official and p.volume is not None and volume not in by_volume
                and (tied(p) or anchored or (author_anchor and sources.author_matches(p.author, result.writers)))):
                unmapped.append(
                    {
                        "volume": volume,
                        "title": p.title,
                        "isbn": p.isbn,
                        "published": p.published.isoformat(),
                        "source": p.source,
                    }
                )
            diagnostics.append(f"{label}: awaiting explicit contents for ISBN {p.isbn}")
            continue
        try:
            refs = await references(db, sid, series.title, p)
            author_tied = author_anchor and sources.author_matches(p.author, result.writers)
            run_tied = tied(p)
            # For standalone trades a generic author/title match or another
            # book's run anchor is insufficient. A recent reprint can cite
            # the same issue numbers from a completely different series.
            if p.volume is None and not run_tied:
                if not (author_tied or sources.author_matches(p.author, result.writers)):
                    diagnostics.append(f"{label}: no edition-specific run evidence")
                    continue
            verified = (p.official or p.printed_index) and (
                run_tied or (p.volume is not None and (
                    author_tied or (
                        anchored and (not result.writers or not p.author
                                      or sources.author_matches(p.author, result.writers))
                    )
                ))
            )
            source_type = (
                "Published edition index (ISBN-checked)"
                if p.printed_index
                else "Publisher/distributor paperback catalog"
                if p.official
                else "Secondary edition record"
            )
            b = Book(
                volume=p.volume,
                book_id=by_volume[volume].get("book_id")
                if volume in by_volume
                else stable_id(p.isbn),
                title=p.title,
                isbn=p.isbn,
                publisher=publisher,
                published=p.published,
                publisher_cover=p.cover,
                confidence="verified" if verified else "estimated",
                evidence=(
                    f"{source_type}: {p.source}; "
                    f"contents: {p.content}. "
                    + (
                        "Series run matched."
                        if verified
                        else "Review before assembly; official edition or series run not confirmed."
                    )
                ),
                issues=refs,
            )
            book = resolve(Draft(books=[b]), sid, items)[0]
        except (ValueError, TypeError) as exc:
            diagnostics.append(f"{label}: {str(exc)[:180]}; {p.content[:200]} ({p.source})")
            continue
        if rejected_candidate(book, previous):
            continue
        if volume in by_volume:
            old = by_volume[volume]
            if old.get("volume") != p.volume:
                diagnostics.append(
                    f"{label}: existing ISBN already mapped under another title or ordinal"
                )
                continue
            if not compatible_existing(old, book) or (
                p.printed_index and old.get("confidence") == "estimated"
            ):
                message = (
                    f"{label}: {'published edition' if p.printed_index else 'official catalog'} "
                    f"differs from existing boundaries ({p.content[:160]}). Review suggested boundaries."
                )
                if (
                    (p.printed_index or verified)
                    and old.get("isbn", "") in {"", book["isbn"]}
                    and old.get("edition") == "paperback"
                ):
                    proposals.append({"book": book, "message": message})
                else:
                    diagnostics.append(message)
            continue
        if volume in suppressed:
            continue
        if any(book_key(other) == book_key(book) for other in existing + additions):
            notices.append(f"{label}: collection identity already in use; review boundaries")
            continue
        if not verified:
            # Unverified editions are suggestions only, including numbered books.
            message = f"{label}: confirm the series run and collected issues before assembly"
            proposals.append({"book": book, "message": message})
            continue
        if len(existing) + len(additions) >= 500 or total + len(book["issues"]) > 5000:
            notices.append("Series map limit reached")
            break
        if occupied & ref_keys(book):
            # Same complete reading list under another ISBN/title is a
            # duplicate edition, not another set of boundaries.
            if any(
                [identity(r) for r in other["issues"]] == [identity(r) for r in book["issues"]]
                and (other.get("confidence") != "estimated" or not verified)
                for other in existing + additions
            ):
                diagnostics.append(f"{label}: collected issues already mapped")
                continue
            # A conflicting new pair has no trusted "first" volume. Keep both
            # out of the assembly lane, independent of processing order.
            if verified:
                for other in additions:
                    if ref_keys(other) & ref_keys(book):
                        contested.add(slot(other))
            conflicts = overlap_details(book, existing + additions)
            message = f"{label}: overlaps an existing TPB ({'; '.join(conflicts)}); manual review required"
            if p.printed_index or verified:
                proposals.append({"book": book, "message": message})
                occupied.update(ref_keys(book))
            else:
                diagnostics.append(message)
            continue
        if p.printed_index:
            # The actual printed edition has known catalog errata. Require
            # explicit review even if no overlapping issues remain.
            message = (
                f"{label}: published edition correction available; review suggested boundaries"
            )
            proposals.append({"book": book, "message": message})
            continue
        additions.append(book)
        managed[str(volume)] = edition_fingerprint(book)
        occupied.update(ref_keys(book))
        seen.add(volume)
        total += len(book["issues"])
        for ref in book["issues"]:
            if ref.get("series_name") and p.volume is not None:
                notices.append(
                    f"{label}: {ref['series_name']} #{ref['number']} "
                    "awaiting exact catalogue match; add the series or assign the issue in Boundaries"
                )
        if book["confidence"] == "estimated" and p.volume is not None:
            notices.append(f"{label}: confirm the collected issues before assembly")
    if contested:
        for candidate in additions:
            volume = slot(candidate)
            label = book_label(candidate)
            if volume in contested:
                message = f"{label}: conflicting collection contents; review both volumes"
                proposals.append({"book": candidate, "message": message})
                managed.pop(str(volume), None)
                seen.discard(volume)
        additions = [b for b in additions if slot(b) not in contested]
    mapped = merge_reading_order(existing, additions, sid, items)
    if any(r["issue_id"] is None for b in mapped for r in b["issues"]):
        refreshed = await match_local_snapshot(db, sid, mapped, items, data_dir)
        changed |= refreshed != mapped
        mapped = refreshed
    if additions or changed:
        if plan is None:
            plan = TPBPlan(series_id=sid, revision=0, mode=None, books=[])
        plan.books = mapped
        db.add(plan)
    now = time.time()
    phase = "attention" if notices else "partial" if result.incomplete else "completed"
    if not result.succeeded and not notices:
        phase = "partial" if result.incomplete else "failed"
    message = (
        f"{len(additions)} new TPB(s) discovered"
        if additions
        else f"{len(proposals)} suggested boundary correction(s) to review"
        if proposals
        else "No new verified TPB editions found"
        if result.succeeded
        else "Catalog discovery unavailable; will retry"
    )
    if result.incomplete:
        message = f"Partial scan · {len(additions)} new TPB(s) · some sources unavailable"
    return dict(
        phase=phase,
        status=message,
        notices=list(dict.fromkeys(notices)),
        proposals=proposals,
        diagnostics=list(dict.fromkeys(diagnostics))[:60],
        progress=result.progress,
        incomplete=result.incomplete,
        managed=managed,
        unmapped=unmapped,
        repaired=changed,
        added=len(additions),
        seen=sorted(seen),
        seen_ids=sorted(seen_ids | {stable_id(b["isbn"]) for b in additions}),
        known_isbns=known_isbns(mapped, previous),
        rejected=list(previous.get("rejected", [])),
        checked=now,
        next=now + (DAY if result.succeeded and not result.incomplete else RETRY),
    )


def run_identity(series):
    return digest(
        [
            "content-based-editions-v2",
            series.title,
            series.year_start,
            series.year_end,
            series.publisher_id,
            series.comicvine_id,
            series.series_type,
            series.alternate_names,
        ]
    )


async def local_hints(db, series):
    """Comic Vine data already held by Pullbox is an ISBN lead, not edition proof."""
    hints = []
    for code in sources.isbn_codes(series.description or ""):
        hints.append({"isbn": code, "source": f"Local series {series.id}"})
    rows = await db.execute(
        select(Issue.comicvine_id, Issue.description, Issue.title)
        .join(Series, Series.id == Issue.series_id)
        .where(
            (Series.id == series.id) | (Series.parent_series_id == series.id),
            (Issue.issue_type == IssueType.TPB) | (Series.series_type == SeriesType.TPB),
        )
    )
    for cv, description, title in rows:
        for code in sources.isbn_codes(f"{title or ''} {description or ''}"):
            hints.append({"isbn": code, "source": f"Comic Vine issue {cv}" if cv else "Local TPB"})
    return hints


def progress_status(progress):
    return (
        f"Discovering TPBs · {progress['checked']}/{progress['isbns']} ISBNs checked"
        f" · {progress['editions']} editions · {progress['pending']} lookups pending"
    )


async def one(factory, settings, sid: int, signals) -> None:
    cursor_key = f"discovery-cursor:{sid}"
    cache_key = f"discovery-evidence:{sid}"
    async with factory() as db:
        prefs = await preferences(db)
        series = await db.get(Series, sid)
        if not prefs.enabled or not series or series.series_type != SeriesType.STANDARD:
            return
        old = await state(db, key(sid))
        requested = bool(old.get("manual") and old.get("phase") in {"queued", "running"})
        if not requested and not (prefs.discover_boundaries and series.monitored):
            return
        publisher = await db.scalar(
            select(Publisher.name).where(Publisher.id == series.publisher_id)
        )
        plan = await db.scalar(select(TPBPlan).where(TPBPlan.series_id == sid))
        books = list(plan.books) if plan else []
        identity_before = run_identity(series)
        run = await state(db, cursor_key)
        if run.get("identity") != identity_before or old.get("phase") != "running":
            run = {}
        initial = set(run.get("initial", [slot(b) for b in books]))
        previous = await state(db, cache_key)
        cache = (
            previous.get("facts", {})
            if (
                previous.get("identity") == identity_before
                and previous.get("checked", 0) > time.time() - DAY * 7
            )
            else {}
        )
        known = known_isbns(books, old if requested else {})
        hints = await local_hints(db, series) if not run else []
        writer_rows = (
            await db.execute(
                select(Creator.name, Issue.issue_number)
                .join(IssueCreator, IssueCreator.creator_id == Creator.id)
                .join(Issue, Issue.id == IssueCreator.issue_id)
                .where(
                    Issue.series_id == sid,
                    Issue.issue_type == IssueType.ISSUE,
                    Issue.issue_number >= 1,
                    Issue.issue_number <= 3,
                    func.lower(IssueCreator.role).in_(["writer", "script", "story"]),
                )
                .order_by(Issue.issue_number, Creator.name)
            )
        ).all()
        writers = (
            tuple(run.get("writers", ()))
            if run
            else tuple(
                dict.fromkeys(name for name, number in writer_rows if number == writer_rows[0][1])
            )
        )
        title = re.sub(
            r"\s*\(\d{4}(?:\s*[-–—]\s*(?:present|ongoing|\d{4})?)?\)\s*$",
            "",
            series.title,
            flags=re.I,
        )
        title = re.sub(r"\s+vol(?:ume)?\.?\s*\d{1,3}$", "", title, flags=re.I)
        year = series.year_start or split_title(series.title).year
        await put(
            db,
            key(sid),
            {
                **old,
                "phase": "running",
                "manual": requested,
                "status": old.get("status") if run else "Searching official TPB catalogs",
                "notices": [],
                "diagnostics": [],
                "proposals": [],
            },
        )
        await db.commit()

    # No database transaction or library lock remains open across provider I/O.
    async def checkpoint(cursor, progress):
        async with factory() as db:
            current = await state(db, key(sid))
            if current.get("phase") != "running":
                return
            await put(
                db,
                cursor_key,
                {
                    "identity": identity_before,
                    "initial": sorted(initial),
                    "writers": list(writers),
                    "cursor": cursor,
                },
            )
            await put(
                db,
                key(sid),
                {
                    **current,
                    "status": progress_status(progress),
                    "progress": progress,
                    "incomplete": True,
                },
            )
            await db.commit()

    if publisher:
        result = await sources.search(
            title,
            publisher,
            year,
            known,
            writers,
            continuation=run.get("cursor"),
            local=hints,
            cache=cache,
            checkpoint=checkpoint,
        )
    else:
        result = sources.SearchResult(
            [], False, ["Series publisher is unknown; review metadata"], False
        )
    async with factory() as db:
        series = await db.get(Series, sid)
        prefs = await preferences(db)
        if not series:
            return
        current = await state(db, key(sid))
        if (
            not prefs.enabled
            or (
                not current.get("manual")
                and (not prefs.discover_boundaries or not series.monitored)
            )
            or identity_before != run_identity(series)
        ):
            await put(
                db,
                key(sid),
                {
                    **current,
                    "phase": "paused",
                    "status": "Discovery paused; settings or series changed",
                },
            )
            await db.commit()
            return
        if result.continuation:
            cursor = result.continuation
            await put(
                db,
                cursor_key,
                {
                    "identity": identity_before,
                    "initial": sorted(initial),
                    "writers": list(writers),
                    "cursor": cursor,
                },
            )
            await put(
                db,
                key(sid),
                {
                    **current,
                    "phase": "running",
                    "incomplete": True,
                    "resume_at": max(time.time() + 3, cursor.get("resume_at", 0)),
                    "progress": result.progress,
                    "status": progress_status(result.progress),
                    "diagnostics": result.notices[:60],
                },
            )
            await db.commit()
            return
        try:
            report = await apply(
                db, sid, series, publisher or "", result, initial, current, settings.data_dir
            )
            if result.evidence and result.succeeded:
                await put(
                    db,
                    cache_key,
                    {"identity": identity_before, "checked": time.time(), "facts": result.evidence},
                )
            await put(db, cursor_key, {})
            await put(db, key(sid), report)
            await db.commit()
        except (IntegrityError, StaleDataError):
            await db.rollback()
            # A concurrent operator change wins. Reconcile against the newest plan.
            current = await state(db, key(sid))
            await put(
                db,
                key(sid),
                {
                    **current,
                    "phase": "running",
                    "status": "Map changed during discovery; retrying later",
                    "resume_at": time.time() + 60,
                },
            )
            await db.commit()
            return
    if report["added"] or report["repaired"]:
        for signal in signals:
            signal.set()


async def next_target(factory) -> int | None:
    async with factory() as db:
        prefs = await preferences(db)
        if not prefs.enabled:
            return None
        rows = (
            await db.execute(
                select(Series.id, Series.monitored)
                .where(Series.series_type == SeriesType.STANDARD)
                .order_by(Series.id)
            )
        ).all()
        records = {
            int(k.removeprefix(PREFIX)): value
            for k, value in (
                await db.execute(
                    select(TPBState.key, TPBState.value).where(TPBState.key.startswith(PREFIX))
                )
            ).all()
            if k.removeprefix(PREFIX).isdigit()
        }
        paused = False
        for sid, monitored in rows:
            old = records.get(sid, {})
            if (
                old.get("phase") in {"queued", "running"}
                and not old.get("manual")
                and not (prefs.discover_boundaries and monitored)
            ):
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
                        await put(
                            db,
                            key(sid),
                            {
                                **old,
                                "phase": "failed",
                                "status": "Discovery failed; will retry",
                                "next": time.time() + RETRY,
                            },
                        )
                        await db.commit()
                except Exception:
                    log.exception("tpb_boundary_discovery_status_failed", series_id=sid)
        # Limit work on large libraries, and allow other metadata operations to run.
        if sid is not None:
            await asyncio.sleep(5)
            wakeup.set()
