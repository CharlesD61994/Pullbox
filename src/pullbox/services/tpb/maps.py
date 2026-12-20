"""Resolve numbers once at review time. Never infer gaps or silently remap IDs."""

import hashlib
import json
import re
from datetime import date
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, field_validator
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.issue_numbers import format_issue_number, normalize_issue_number_text
from pullbox.models.direct_acquisition import DirectAcquisitionAttempt, DirectAcquisitionState
from pullbox.models.download import DownloadHistory, DownloadState
from pullbox.models.pending_match import PendingMatch, PendingMatchStatus
from pullbox.models.issue import Issue, IssueStatus, IssueType
from pullbox.models.library import LibraryFile, LibraryRoot
from pullbox.models.series import Series
from pullbox.models.tpb import TPBState

from .series_identity import child_kind, local_series, name_key, split_title

type Record = dict[str, Any]
Mode = Literal["legacy", "issues", "tpbs", "latest"]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, str_max_length=4000)


class Preferences(Strict):
    enabled: bool = False
    automatic: bool = False
    in_place: bool = False
    replace_referenced: bool = False
    mode: Mode = "legacy"
    staging: str = Field("tpb", pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    discover: bool = False
    discover_boundaries: bool = False
    apply: bool = True
    embed: bool = True
    batch: bool = True
    retry: bool = False
    preserve: bool = True
    verify_pages: bool = True
    komga: bool = False
    repair_komga_metadata: bool = False


class Ref(Strict):
    comicvine_id: PositiveInt | None = None
    issue_id: PositiveInt | None = None
    series_id: PositiveInt | None = None
    number: str | None = None
    # A publisher-named external issue whose exact local identity is not yet known.
    series_name: str | None = Field(None, min_length=1, max_length=230)


class Book(Strict):
    # Old plans are addressed by volume. New catalogue entries have a durable
    # identity outside the legacy range and safe to round-trip in JavaScript.
    volume: PositiveInt | None = Field(default=None, le=999999)
    book_id: int | None = Field(default=None, ge=1_000_000, le=2**53 - 1)
    title: str = Field(min_length=1, max_length=230)
    isbn: str = ""
    publisher: str = ""
    language: str = Field("en", pattern="^[a-z]{2}$")
    edition: Literal["paperback", "hardcover", "deluxe", "omnibus", "compendium", "variant"] = (
        "paperback"
    )
    published: date | None = None
    collection_cv: PositiveInt | None = None
    publisher_cover: str = ""
    summary: str = ""
    creators: dict[
        Literal["Writer", "Penciller", "Inker", "Colorist", "CoverArtist", "Editor", "Letterer"],
        str,
    ] = Field(default_factory=dict)
    confidence: Literal["manual", "estimated", "verified"] = "manual"
    evidence: str = ""
    missing_extras: str = ""
    issues: list[Ref] = Field(default_factory=list, max_length=500)
    issue_range: tuple[int, int] | None = None

    @field_validator("isbn")
    @classmethod
    def isbn_checksum(cls, value: str) -> str:
        code = re.sub(r"[\s-]", "", value.upper())
        if not code:
            return ""
        if re.fullmatch(r"\d{9}[\dX]", code):
            if sum((10 - i) * (10 if n == "X" else int(n)) for i, n in enumerate(code)) % 11:
                raise ValueError("Invalid ISBN-10")
            code = "978" + code[:9]
            code += str(-sum(int(n) * (1 + 2 * (i % 2)) for i, n in enumerate(code)) % 10)
        if (
            not re.fullmatch(r"97[89]\d{10}", code)
            or sum(int(n) * (1 + 2 * (i % 2)) for i, n in enumerate(code)) % 10
        ):
            raise ValueError("Invalid ISBN-13")
        return code


class Draft(Strict):
    revision: int = 0
    mode: Mode | None = None
    books: list[Book] = Field(max_length=500)
    token: str = ""
    reviewed_proposals: list[str] = Field(default_factory=list, max_length=500)


def digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def stable_id(isbn: str, collection_cv=None, title="") -> int:
    """A series-scoped ID seeded once at import. Never derived from position."""
    seed = (
        ("isbn", isbn)
        if isbn
        else ("cv", collection_cv)
        if collection_cv
        else ("title", name_key(title))
    )
    return 1_000_000 + int(digest(seed)[:12], 16)


def book_key(book: Record) -> int:
    """Action/journal key. Legacy maps keep their existing addresses and hashes."""
    return book.get("book_id") or book["volume"]


def slot(book: Record) -> int:
    """Keep numbered shelf details and existing deletion history addressable."""
    return book.get("volume") or book["book_id"]


def addressed(book: Record, key: int) -> bool:
    return key == book_key(book) or (key is not None and key == book.get("volume"))


def book_label(book: Record) -> str:
    return f"TPB {book['volume']}" if book.get("volume") else book["title"]


def reading_order(book: Record, sid: int, items: dict[int, Record]) -> tuple:
    # The first listed issue of a crossover can belong to another series.
    # Never reorder the publisher's list of issues inside the book.
    numbers = [
        int(r["number"])
        for r in book["issues"]
        if r.get("series_id") == sid
        and r.get("number")
        and r["number"].isascii()
        and r["number"].isdigit()
        and items.get(r.get("issue_id"), {}).get("kind", "issue") == IssueType.ISSUE
    ]
    return (min(numbers, default=float("inf")), book.get("published") or "9999", slot(book))


async def state(db: AsyncSession, key: str) -> Record:
    row = await db.scalar(select(TPBState).where(TPBState.key == key))
    return row.value if row else {}


async def put(db: AsyncSession, key: str, value: Record) -> None:
    row = await db.scalar(select(TPBState).where(TPBState.key == key))
    if row:
        row.value = value
    else:
        db.add(TPBState(key=key, value=value))


async def preferences(db: AsyncSession) -> Preferences:
    return Preferences.model_validate(await state(db, "settings"))


INDIVIDUAL_KINDS = {IssueType.ISSUE, IssueType.ANNUAL, IssueType.SPECIAL, IssueType.ONE_SHOT}
REF_FIELDS = ("comicvine_id", "issue_id", "series_id", "number")


def number_key(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        return normalize_issue_number_text(value)
    except ValueError:
        return value


def dump_ref(ref: Ref) -> Record:
    # Do not add a null field to old maps: their build/recovery hashes stay stable.
    return ref.model_dump(exclude={"series_name"} if ref.series_name is None else set())


def ref_label(ref: Record) -> str:
    if ref.get("series_name"):
        return f"{ref['series_name']} #{ref['number']}"
    return f"#{ref['number']}" if ref.get("number") else f"CV {ref.get('comicvine_id')}"


# Share the same active-history definition as the native issue acquisition gate.
def active_download_filter():
    return or_(
        DownloadHistory.state.in_({
            DownloadState.QUEUED, DownloadState.SENT, DownloadState.DOWNLOADING,
            DownloadState.FINALIZING, DownloadState.PAUSED, DownloadState.RETRY_PENDING,
            DownloadState.POST_PROCESSING,
        }),
        and_(DownloadHistory.state == DownloadState.COMPLETED,
             DownloadHistory.imported_at.is_(None)),
    )


def valid_individual_file(path: str | None, base: str | None) -> bool:
    """Validate a stale association locally, without discovering or moving files."""
    if not path or not base:
        return False
    try:
        from .publication import source_path

        source = source_path(path, base).resolve(strict=True)
        root = Path(base).resolve(strict=True)
        return source.is_relative_to(root) and source.is_file() and source.stat().st_size > 0
    except (OSError, ValueError, RuntimeError):
        return False


async def acquisition_labels(db: AsyncSession, ids: set[int]) -> dict[int, str]:
    """Explain existing queue/review records without dispatching another request."""
    result = {}
    keys = sorted(ids)
    labels = {
        DownloadState.QUEUED: "Queued",
        DownloadState.SENT: "Waiting for client",
        DownloadState.DOWNLOADING: "Downloading",
        DownloadState.FINALIZING: "Finalizing",
        DownloadState.PAUSED: "Paused",
        DownloadState.RETRY_PENDING: "Waiting for retry",
        DownloadState.COMPLETED: "Waiting for import",
        DownloadState.POST_PROCESSING: "Waiting for import",
    }
    for offset in range(0, len(keys), 500):
        batch = keys[offset:offset + 500]
        for i, status in await db.execute(
            select(DownloadHistory.issue_id, DownloadHistory.state)
            .where(DownloadHistory.issue_id.in_(batch), active_download_filter())
            .order_by(DownloadHistory.id.desc())
        ):
            result.setdefault(i, labels.get(status, "Queued"))
        # The durable direct record can still be active when history is absent.
        direct_labels = {
            DirectAcquisitionState.PLANNED: "Direct transfer planned",
            DirectAcquisitionState.QUEUED: "Direct transfer queued",
            DirectAcquisitionState.RESOLVING: "Direct transfer resolving",
            DirectAcquisitionState.DOWNLOADING: "Direct transfer active",
            DirectAcquisitionState.VALIDATING: "Direct transfer validating",
            DirectAcquisitionState.POST_PROCESSING: "Waiting for import",
            DirectAcquisitionState.RETRY_PENDING: "Waiting for retry",
            DirectAcquisitionState.PAUSED: "Paused",
        }
        unmatched = [i for i in batch if i not in result]
        if unmatched:
            for i, status in await db.execute(
                select(DirectAcquisitionAttempt.issue_id, DirectAcquisitionAttempt.state)
                .where(DirectAcquisitionAttempt.issue_id.in_(unmatched),
                       DirectAcquisitionAttempt.state.in_(list(direct_labels)))
                .order_by(DirectAcquisitionAttempt.id.desc())
            ):
                result.setdefault(i, direct_labels[status])
        for i in await db.scalars(select(PendingMatch.issue_id).where(
            PendingMatch.issue_id.in_(batch), PendingMatch.status == PendingMatchStatus.PENDING,
        )):
            result.setdefault(i, "Waiting for approval")
    return result


async def catalog(
    db: AsyncSession, sid: int, refs: list[Ref], *, data_dir: Path | None = None
) -> dict[int, Record]:
    ids = {r.issue_id for r in refs if r.issue_id}
    cvs = {r.comicvine_id for r in refs if r.comicvine_id}
    # Determine uniqueness across series, not just issues. Two same-title runs
    # must remain ambiguous even when only one has catalogued issue #1.
    names = list(dict.fromkeys(r.series_name for r in refs if r.series_name))
    local = await local_series(db, sid, names)
    external_ids = {name: ids[0] for name, ids in local.items() if len(ids) == 1}
    parent = await db.get(Series, sid) if names else None
    named = {}
    for name, series_id in external_ids.items():
        named.setdefault(series_id, []).append(name)
    related = {r.series_id for r in refs if r.series_id and r.number and not r.issue_id}
    ambiguous_names = {}
    for name, runs in local.items():
        if len(runs) != 1:
            for run in runs:
                ambiguous_names.setdefault(run, []).append(name)
    # Specials can also be catalogue issues inside another regular series,
    # rather than independent one-shot/annual series. Match the issue kind
    # and the issue's release year (not the parent run's starting year).
    child_bases = {}
    if parent:
        for name in names:
            if local[name]:
                continue
            parsed = split_title(name)
            child = re.fullmatch(r"(.+) (annual|special|one shot)", parsed.base)
            if child:
                child_bases[name] = (child[1], child[2].replace(" ", "_"))
            elif child_kind(name, parent):
                child_bases[name] = (parent.title, child_kind(name, parent))
    bases = await local_series(db, sid, list(dict.fromkeys(base for base, _ in child_bases.values())))
    embedded = {}
    for name, (base, kind) in child_bases.items():
        runs = bases.get(base, [])
        for run in runs:
            embedded.setdefault(run, []).append((name, kind, len(runs) == 1))
    pending_numbers = {
        int(r.number) for r in refs if r.series_name and r.number
        and len(r.number) <= 9 and r.number.isascii() and r.number.isdigit()
    }
    # A high legacy number can distinguish runs only if every competing
    # run is known to be complete and its numbered range excludes that issue.
    # A missing issue in a partially catalogued run is NOT evidence.
    complete_ranges = {}
    if ambiguous_names:
        ranges = await db.execute(
            select(Series.id, Series.issue_count, func.count(func.distinct(Issue.issue_number)),
                   func.min(Issue.issue_number), func.max(Issue.issue_number))
            .join(Issue, Issue.series_id == Series.id)
            .where(Series.id.in_(ambiguous_names), Series.year_end.is_not(None),
                   Series.issue_count > 0, Issue.issue_type == IssueType.ISSUE)
            .group_by(Series.id, Series.issue_count)
        )
        complete_ranges = {
            run: (lo, hi) for run, expected, count, lo, hi in ranges
            if count >= expected and lo is not None and hi is not None
        }

    def unique_number(label, series_id, number):
        # Explicitly named annuals/specials are handled by kind/year, not
        # a regular run's numeric bounds.
        if re.search(r"\b(?:annual|special|one shot)$", split_title(label).base):
            return False
        if not number or not number.isascii() or not number.isdigit() or len(number) > 9:
            return False
        n = int(number)
        return all(
            other == series_id or (
                other in complete_ranges
                and not complete_ranges[other][0] <= n <= complete_ranges[other][1]
            )
            for other in local[label]
        )

    extra_runs = set(ambiguous_names) | set(embedded)
    q = (
        select(
            Issue.id,
            Issue.comicvine_id,
            Issue.issue_number_text,
            Issue.issue_number,
            Issue.store_date,
            Issue.release_date,
            Issue.issue_type,
            Issue.status,
            Issue.title,
            Series.id,
            Series.title,
            Series.year_start,
            Series.monitored,
            LibraryFile.id,
            LibraryRoot.enabled,
            LibraryFile.file_path,
            LibraryRoot.path,
            Issue.manual_skip,
        )
        .join(Series, Series.id == Issue.series_id)
        .outerjoin(LibraryFile, LibraryFile.issue_id == Issue.id)
        .outerjoin(LibraryRoot, LibraryRoot.id == LibraryFile.library_root_id)
        .where(
            or_(
                Series.id == sid,
                Issue.id.in_(ids),
                Issue.comicvine_id.in_(cvs),
                Series.id.in_(set(external_ids.values()) | related),
                (Series.id.in_(extra_runs) & Issue.issue_number.in_(pending_numbers)),
            )
        )
        .order_by(Issue.issue_number, Issue.id)
    )
    items = {}
    stale_files = {}
    for (
        i,
        cv,
        n,
        numeric,
        store_date,
        released,
        kind,
        status,
        title,
        series,
        name,
        series_year,
        monitored,
        file,
        enabled,
        file_path,
        root_path,
        manual_skip,
    ) in await db.execute(q):
        duplicate = i in items
        items[i] = dict(
            issue_id=i,
            comicvine_id=cv,
            number=n or format_issue_number(numeric),
            kind=kind.value,
            status=status.value,
            title=title,
            series_id=series,
            series=name,
            series_year=series_year,
            issue_date=(store_date or released).isoformat() if (store_date or released) else None,
            monitored=monitored,
            owned=status == IssueStatus.OWNED
            and file is not None
            and bool(enabled)
            and not duplicate,
            ambiguous=duplicate,
            has_file=file is not None,
            root_enabled=bool(enabled),
            tpb_owned=False,
        )
        if duplicate:
            stale_files.pop(i, None)
        elif (kind in INDIVIDUAL_KINDS and not manual_skip and file is not None
              and enabled and status in {IssueStatus.SKIPPED, IssueStatus.WANTED, IssueStatus.UNKNOWN}
              and valid_individual_file(file_path, root_path)):
            stale_files[i] = status.value
        if not names or kind not in INDIVIDUAL_KINDS:
            continue
        aliases = [
            name_key(label)
            for label in named.get(series, ())
            if series != sid or kind == IssueType.ISSUE
        ]
        candidates = [name_key(label) for label in ambiguous_names.get(series, ())]
        if kind == IssueType.ISSUE:
            aliases.extend(
                name_key(label) for label in ambiguous_names.get(series, ())
                if unique_number(label, series, items[i]["number"])
            )
        for label, expected_kind, unique in embedded.get(series, ()):
            if kind.value != expected_kind:
                continue
            year = split_title(label).year
            if year and (not (store_date or released) or (store_date or released).year != year):
                continue
            (aliases if unique else candidates).append(name_key(label))
        if aliases:
            items[i]["external_names"] = list(dict.fromkeys(aliases))
        if aliases or candidates:
            items[i]["external_candidates"] = list(dict.fromkeys(aliases + candidates))
    # Do not display or repair stale ownership while an actual acquisition is active.
    activity = await acquisition_labels(db, {i for i, item in items.items() if not item["owned"]})
    for i, item in items.items():
        if (i in stale_files and activity.get(i) in {None, "Waiting for approval"}
            and not item["ambiguous"]):
            item.update(owned=True, status="owned", native_status=stale_files[i])
        elif not item["owned"]:
            if i in activity:
                item["acquisition_status"] = activity[i]
            elif item["status"] == "downloading":
                item["acquisition_status"] = "No active download — status needs recovery"
    candidates = {
        i
        for i, item in items.items()
        if not item["has_file"] and item["status"] in {"owned", "wanted", "skipped"}
    }
    if candidates:
        # Local imports avoid the archive/maps module cycle.
        from pullbox.config import get_settings

        from .ownership import verified_sources

        for i, manifest in (
            await verified_sources(
                db, data_dir if data_dir is not None else get_settings().data_dir, candidates
            )
        ).items():
            items[i].update(
                owned=True,
                status="owned",
                tpb_owned=True,
                parked=manifest.get("parked", False),
                source_volume=manifest["volume"],
                source_book_id=manifest.get("book_id"),
                source_series=manifest["series_id"],
            )
    return items


def matches(ref: Record, item: Record | None) -> bool:
    return bool(item and all(item.get(k) == v for k, v in ref.items() if v is not None))


def reference_indexes(sid: int, items: dict[int, Record]) -> tuple[dict, dict]:
    cvs = {x["comicvine_id"]: x for x in items.values() if x["comicvine_id"]}
    numbers = {
        number_key(x["number"]): x
        for x in items.values()
        if x["series_id"] == sid and x["kind"] == IssueType.ISSUE
    }
    return cvs, numbers


def reference(item: Record) -> Record:
    return {k: item[k] for k in REF_FIELDS}


def reference_identity(ref: Record) -> tuple:
    if ref.get("series_name"):
        return ("external", name_key(ref["series_name"]), ref["number"])
    if ref["issue_id"] is not None:
        return ("local", ref["issue_id"])
    if ref["comicvine_id"] is not None:
        return ("cv", ref["comicvine_id"])
    return ("number", ref["series_id"], ref["number"])


def pending_match(
    ref: Record, sid: int, cvs: dict, numbers: dict, items: dict[int, Record] | None = None
) -> Record | None:
    if ref.get("series_name"):
        candidates = [
            item
            for item in (items or {}).values()
            if name_key(ref["series_name"]) in item.get("external_names", [])
            and number_key(item["number"]) == number_key(ref["number"])
            and item["kind"] in INDIVIDUAL_KINDS
        ]
        return reference(candidates[0]) if len(candidates) == 1 else None
    if ref["comicvine_id"] is not None:
        item = cvs.get(ref["comicvine_id"])
    elif ref["series_id"] == sid and ref["number"] is not None:
        item = numbers.get(number_key(ref["number"]))
    elif ref.get("series_id") and ref.get("number"):
        possible = [
            x
            for x in (items or {}).values()
            if x["series_id"] == ref["series_id"]
            and x["kind"] == IssueType.ISSUE
            and number_key(x["number"]) == number_key(ref["number"])
        ]
        item = possible[0] if len(possible) == 1 else None
    else:
        return None
    normalized = {**ref, "number": number_key(ref.get("number"))}
    if not item or item["kind"] not in INDIVIDUAL_KINDS:
        return None
    return reference(item) if matches(normalized, item) else None


def hydrate_pending(books: list[Record], sid: int, items: dict[int, Record]) -> list[Record]:
    """Bind future references only when their exact catalog identities become available."""
    cvs, numbers = reference_indexes(sid, items)
    result = []
    assigned = {r["issue_id"] for b in books for r in b["issues"] if r["issue_id"] is not None}
    for book in books:
        refs = book["issues"]
        used = {r["issue_id"] for r in refs if r["issue_id"] is not None}
        updated = []
        for ref in refs:
            found = None
            if ref["issue_id"] is None:
                found = pending_match(ref, sid, cvs, numbers, items)
            elif (
                ref.get("comicvine_id")
                and ref["issue_id"] not in items
                and ref.get("series_id")
                and ref.get("number")
            ):
                # An orphaned row ID can be repaired only if CV ID, series
                # and exact number independently agree. Never retarget a live ID.
                found = pending_match({**ref, "issue_id": None}, sid, cvs, numbers, items)
            if (
                found
                and found["issue_id"] not in used
                and (not ref.get("series_name") or found["issue_id"] not in assigned)
            ):
                used.add(found["issue_id"])
                assigned.add(found["issue_id"])
                updated.append(found)
            else:
                updated.append(ref)
        result.append({**book, "issues": updated})
    return result


async def reconcile_map(
    db, sid: int, books: list[Record], items: dict[int, Record]
) -> list[Record]:
    """Repair exact pending and orphan references without invalidating live archives."""
    updated = hydrate_pending(books, sid, items)
    if updated == books:
        return books
    from .scan_guard import active_transfers

    protected = {
        r["review"]["volume"]
        for r in await active_transfers(db, sid)
        if r["review"]["series_id"] == sid
    }
    for i, old in enumerate(books):
        if updated[i] == old:
            continue
        build = await state(db, build_key(sid, old))
        if book_key(old) in protected or build.get("file") or build.get("manifest"):
            updated[i] = old
    return updated


def resolve(draft: Draft, sid: int, items: dict[int, Record]) -> list[Record]:
    cvs, numbers = reference_indexes(sid, items)
    count = 0
    volumes, identifiers = set(), set()
    result = []
    for b in draft.books:
        if b.volume is not None:
            if b.volume in volumes:
                raise ValueError(f"Duplicate TPB {b.volume}")
            volumes.add(b.volume)
        identifier = b.book_id
        if not b.volume and not identifier:
            identifier = stable_id(b.isbn, b.collection_cv, b.title)
        if identifier:
            if identifier in identifiers:
                raise ValueError(f"Duplicate collection identity for {b.title}")
            identifiers.add(identifier)
        if b.confidence == "verified" and not b.evidence:
            raise ValueError("Include the source for verified boundaries.")
        if bool(b.issues) == bool(b.issue_range):
            raise ValueError("Specify either ordered issues or one inclusive range.")
        selected = []
        if b.issue_range:
            lo, hi = b.issue_range
            if hi < lo or hi - lo >= 500:
                raise ValueError("Invalid range (maximum 500 issues).")
            for num in range(lo, hi + 1):
                found = numbers.get(str(num))
                selected.append(
                    reference(found) if found else dump_ref(Ref(series_id=sid, number=str(num)))
                )
        for r in b.issues:
            ref = dump_ref(r)
            if r.series_name:
                if (
                    r.issue_id
                    or r.comicvine_id
                    or r.series_id
                    or not r.number
                    or not re.fullmatch(r"\d+", r.number)
                ):
                    raise ValueError(
                        "Named external references require a series title and issue number only."
                    )
                selected.append(pending_match(ref, sid, cvs, numbers, items) or ref)
                continue
            if r.issue_id is not None:
                found = items.get(r.issue_id)
                if found and matches(ref, found):
                    selected.append(reference(found))
                    continue
            else:
                found = pending_match(ref, sid, cvs, numbers, items)
                if found:
                    selected.append(found)
                    continue
                # Unknown remote IDs and exact regular numbers in this series are
                # intentional pending references, not acquired issues.
                if (r.comicvine_id and r.comicvine_id not in cvs) or (
                    not r.comicvine_id
                    and r.series_id == sid
                    and r.number
                    and number_key(r.number) not in numbers
                ):
                    selected.append(ref)
                    continue
            raise ValueError(
                f"Unknown or conflicting issue in {b.title}: {r.model_dump(exclude_none=True)}"
            )
        if len({reference_identity(x) for x in selected}) != len(selected):
            raise ValueError(f"Repeated issue in {b.title}")
        count += len(selected)
        if count > 5000:
            raise ValueError("Maximum 5,000 issue references per map.")
        row = b.model_dump(mode="json", exclude={"issue_range"})
        if identifier:
            row["book_id"] = identifier
        else:
            # Adding a null field would invalidate all older build keys.
            row.pop("book_id", None)
        row["issues"] = selected
        result.append(row)
    return result


def edition_key(sid: int, book: Record) -> str:
    return digest(
        [
            sid,
            {
                k: book[k]
                for k in (
                    "book_id",
                    "volume",
                    "title",
                    "isbn",
                    "collection_cv",
                    "publisher",
                    "published",
                    "language",
                    "edition",
                    "publisher_cover",
                )
                if k in book
            },
        ]
    )


def isbn_key(sid: int, book: Record) -> str:
    # Discovery is metadata, not a new boundary or assembly identity.
    return "isbn:" + edition_key(sid, book)


async def effective_book(db: AsyncSession, sid: int, book: Record) -> Record:
    if book["isbn"]:
        return book
    info = await state(db, isbn_key(sid, book))
    return {**book, "isbn": info.get("isbn", "")} if info.get("isbn") else book


def build_key(sid: int, book: Record) -> str:
    return digest([sid, book])


def assembly_blockers(book: Record, items: dict[int, Record]) -> list[str]:
    reasons = []
    if not book["issues"]:
        reasons.append("No issues assigned.")
    if book["confidence"] == "estimated":
        reasons.append("Boundaries require confirmation (Manual or Verified).")
    for ref in book["issues"]:
        label = ref_label(ref)
        if ref["issue_id"] is None:
            reasons.append(f"Issue {label}: not yet catalogued or mapping needs review.")
            continue
        item = items.get(ref["issue_id"])
        if not matches(ref, item):
            reasons.append(f"Issue {label}: invalid issue mapping.")
        elif item["ambiguous"]:
            reasons.append(f"Issue {label}: multiple source files detected.")
        elif item.get("tpb_owned"):
            continue
        elif item["status"] != IssueStatus.OWNED:
            reasons.append(f"Issue {label}: {item['status']}, not owned.")
        elif not item["has_file"]:
            reasons.append(f"Issue {label}: missing individual file association.")
        elif not item["root_enabled"]:
            reasons.append(f"Issue {label}: library root disabled or unavailable.")
    return reasons


def eligible(book: Record, items: dict[int, Record]) -> bool:
    return not assembly_blockers(book, items)
