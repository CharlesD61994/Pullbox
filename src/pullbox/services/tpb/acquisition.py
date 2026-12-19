"""Keep collection metadata available without acquiring TPB editions as issues."""

from sqlalchemy import exists, select

from pullbox.core.release_parser import parse_release_title
from pullbox.models.issue import Issue, IssueType
from pullbox.models.tpb import TPBState


def individual_target():
    """Preserve native collection searches when assembly is disabled."""
    enabled = exists().where(
        TPBState.key == "settings", TPBState.value["enabled"].as_boolean().is_(True)
    )
    return (Issue.issue_type != IssueType.TPB) | ~enabled


def is_trade(title: str) -> bool:
    parsed = parse_release_title(title)
    return bool(parsed and parsed.issue_type == IssueType.TPB)


async def acquisition_blocker(db, issue_id: int, *titles: str) -> str | None:
    """Recheck even manual, previously reviewed and direct-provider submissions."""
    from pullbox.config import get_settings

    from .ownership import PREFIX, verified_sources

    if await db.scalar(
        select(TPBState.id).where(TPBState.key == PREFIX + str(issue_id))
    ) and await verified_sources(db, get_settings().data_dir, {issue_id}):
        return "This issue is already in TPB recovery storage. Restore it before replacing it."
    if any(is_trade(title) for title in titles if title):
        if await db.scalar(
            select(TPBState.value["enabled"].as_boolean()).where(TPBState.key == "settings")
        ):
            return "TPB assembly accepts individual issue releases only."
    elif await db.scalar(select(Issue.id).where(Issue.id == issue_id, ~individual_target())):
        return "TPB assembly accepts individual issue targets only."
    return None


# A boundary is an explicit catalogue reference, not a search for a collection.
INDIVIDUAL_TYPES = {IssueType.ISSUE, IssueType.ANNUAL, IssueType.SPECIAL, IssueType.ONE_SHOT}


def _number(summary):
    from pullbox.core.issue_numbers import format_issue_number

    from .maps import number_key

    return number_key(summary.issue_number_text or format_issue_number(summary.issue_number))


async def resolve_pending(db, sid, ref, *, offline_only=False, items=None):
    """Resolve one exact individual. Never infer a crossover from a title prefix."""
    from pullbox.composition.services import build_metadata_service
    from pullbox.models.series import Series
    from pullbox.services.catalog.contract import CatalogError
    from pullbox.services.catalog.reader import get_catalog_reader

    from .maps import Ref, catalog, number_key, pending_match, reference_indexes
    from .series_identity import external_name_matches, local_series, split_title

    if items is None:
        items = await catalog(db, sid, [Ref(**ref)])
    match = pending_match(ref, sid, *reference_indexes(sid, items), items)
    if match:
        return await db.get(Issue, match["issue_id"])
    parent = await db.get(Series, sid)
    if not parent:
        raise ValueError("Missing parent series")
    name = ref.get("series_name")
    number = number_key(ref.get("number"))
    cv = ref.get("comicvine_id")
    if cv and any(i["comicvine_id"] == cv for i in items.values()):
        raise ValueError("The local Comic Vine ID conflicts with these boundaries")
    reader = get_catalog_reader()
    cache = db.info.setdefault("tpb_issue_lookup", {})

    async def lookup(key, fetch):
        if offline_only and key[0].startswith("live"):
            raise ValueError("Waiting for a local catalogue match")
        if key not in cache:
            cache[key] = await fetch()
        return cache[key]

    async def offline(key, fetch):
        if reader.available:
            try:
                return await lookup(key, fetch)
            except (CatalogError, OSError, ValueError):
                pass
        return None

    local = None
    if name:
        candidates = (await local_series(db, sid, [name]))[name]
        if len(candidates) > 1:
            raise ValueError("Multiple local series match; assign the exact issue ID in Boundaries")
        if candidates:
            local = await db.get(Series, candidates[0])
        elif split_title(name).base in {"annual", "special", "one shot"}:
            name = f"{parent.title} {name}"
        elif split_title(name).base == split_title(parent.title).base:
            raise ValueError("Unconfirmed series run. Check the year or assign the exact issue ID")
    elif ref.get("series_id"):
        local = await db.get(Series, ref["series_id"])
        if not local:
            raise ValueError("Missing referenced series")
    if local and not local.comicvine_id:
        raise ValueError("Matching local series has no Comic Vine ID; link it in Boundaries")

    service = await lookup(("service",), lambda: build_metadata_service(db))
    if cv:
        meta = await offline(("issue", cv), lambda: reader.issue(cv))
        if not meta and not offline_only:
            meta = (await service.prefetch_issue_metadata_batch([cv])).get(cv)
        if not meta or int(meta.provider_id) != cv or (number and _number(meta) != number):
            raise ValueError("Comic Vine did not confirm this exact issue")
        series_cv = int(meta.series_provider_id)
        if local and local.comicvine_id != series_cv:
            raise ValueError("Comic Vine issue belongs to another series")
    elif local:
        series_cv = local.comicvine_id
    elif name:
        query = split_title(name)
        candidates = {}

        def consider(results):
            for r in results:
                if (
                    external_name_matches(name, r.title, r.year_start)
                    and int(r.provider_id) != parent.comicvine_id
                ):
                    candidates[int(r.provider_id)] = r

        matches = await offline(
            ("series", query.base, query.year),
            lambda: reader.search(query.base, query.year, limit=1000),
        )
        if matches and len(matches) < 1000:
            consider(matches)
        if not candidates:
            for term in dict.fromkeys((query.base, name)):
                results = await lookup(
                    ("live", term), lambda term=term: service.search_external_series(term)
                )
                consider(results)
                if candidates:
                    break
        if len(candidates) != 1:
            reason = "Multiple matching series" if candidates else "No exact series found"
            raise ValueError(f"{reason} in Comic Vine; assign the exact issue ID in Boundaries")
        series_cv = next(iter(candidates))
    else:
        raise ValueError("Missing exact issue reference")

    series = local or await db.scalar(select(Series).where(Series.comicvine_id == series_cv))
    profile = None
    if not series:
        profile = await offline(("profile", series_cv), lambda: reader.series(series_cv))
        if not profile:
            profile = await lookup(
                ("live-profile", series_cv),
                lambda: service.get_series_metadata(series_cv, use_catalog=False),
            )
        if int(profile.provider_id) != series_cv or (
            name and not external_name_matches(name, profile.title, profile.year_start)
        ):
            raise ValueError("Comic Vine did not confirm the referenced series identity")

    def select_summaries(rows):
        return [
            s
            for s in rows
            if (not cv or int(s.provider_id) == cv)
            and (not number or _number(s) == number)
            and s.issue_type in INDIVIDUAL_TYPES
            and (
                cv or (name and (not series or series.id != sid)) or s.issue_type == IssueType.ISSUE
            )
        ]

    rows = await offline(("issues", series_cv), lambda: reader.issues(series_cv))
    matching = select_summaries(rows or [])
    if not matching:
        rows = await lookup(
            ("live-issues", series_cv),
            lambda: service.get_issue_summaries_for_series(series_cv, use_catalog=False),
        )
        matching = select_summaries(rows)
    if len(matching) != 1:
        raise ValueError("Exact individual issue not found or ambiguous in the catalogue")
    summary = matching[0]
    cv = int(summary.provider_id)
    if series is None:
        series = await service.upsert_series_metadata(db, series_cv, profile)
        series.monitored = False
    # Targeted lookups must never move an existing issue to another series or
    # replace the provider ID of another local issue sharing this number.
    existing = await db.scalar(select(Issue).where(Issue.comicvine_id == cv))
    if existing and (
        existing.series_id != series.id or existing.effective_issue_number_text != _number(summary)
    ):
        raise ValueError("Issue ID conflicts with the local catalogue")
    same_number = await db.scalar(
        select(Issue).where(
            Issue.series_id == series.id, Issue.issue_number_text == _number(summary)
        )
    )
    if same_number and (
        same_number.comicvine_id not in {None, cv} or same_number.issue_type not in INDIVIDUAL_TYPES
    ):
        raise ValueError("Issue number conflicts with the local catalogue")
    if offline_only and same_number and same_number.comicvine_id != cv:
        raise ValueError("Review the identity of the existing local issue")
    await service.upsert_issue_summaries(db, series, matching)
    await db.flush()
    issue = await db.scalar(select(Issue).where(Issue.comicvine_id == cv))
    if (
        not issue
        or issue.series_id != series.id
        or issue.issue_type not in INDIVIDUAL_TYPES
        or issue.effective_issue_number_text != _number(summary)
    ):
        raise ValueError("Individual issue could not be catalogued")
    return issue
