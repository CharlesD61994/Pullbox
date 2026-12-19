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


async def resolve_named_external(db, sid, ref):
    """Look up a missing, explicitly named related issue without guessing its ID."""
    from pullbox.composition.services import build_metadata_service
    from pullbox.core.issue_numbers import format_issue_number, normalize_issue_number_text
    from pullbox.models.series import Series

    from .maps import (
        Ref, catalog, external_name_matches, external_name_parts, pending_match,
        reference_indexes,
    )

    name = ref["series_name"]
    number = ref["number"]
    items = await catalog(db, sid, [Ref(**ref)])
    cvs, numbers = reference_indexes(sid, items)
    found = pending_match(ref, sid, cvs, numbers, items)
    if found:
        return await db.get(Issue, found["issue_id"])

    local = [
        series for series in (await db.scalars(select(Series))).all()
        if series.id != sid and external_name_matches(name, series.title, series.year_start)
    ]
    if len(local) > 1:
        raise ValueError("Multiple local series match; assign the exact issue ID in Boundaries")
    if local and not local[0].comicvine_id:
        raise ValueError("Matching local series has no Comic Vine ID; link it in Boundaries")

    service = await build_metadata_service(db)
    parent = await db.get(Series, sid)
    if local:
        series_cv = local[0].comicvine_id
    else:
        base, _ = external_name_parts(name)
        if base in {"annual", "special", "one shot"}:
            raise ValueError("Specify the full external series name in Boundaries")
        candidates = {}
        for query in dict.fromkeys((base, name)):
            for result in await service.search_external_series(query):
                if (external_name_matches(name, result.title, result.year_start)
                        and (not parent or int(result.provider_id) != parent.comicvine_id)):
                    candidates[int(result.provider_id)] = result
        if len(candidates) != 1:
            reason = "Multiple matching series" if candidates else "No exact series found"
            raise ValueError(f"{reason} in Comic Vine; assign the exact issue ID in Boundaries")
        series_cv = next(iter(candidates))

    profile = await service.get_series_metadata(series_cv, use_catalog=False)
    if (int(profile.provider_id) != series_cv
            or not external_name_matches(name, profile.title, profile.year_start)
            or (parent and series_cv == parent.comicvine_id)):
        raise ValueError("Comic Vine did not confirm the external series identity")
    series = await db.scalar(select(Series).where(Series.comicvine_id == series_cv))
    if series is not None and (series.id == sid or not external_name_matches(
        name, series.title, series.year_start
    )):
        raise ValueError("External series conflicts with the local catalogue; review Boundaries")

    summaries = await service.get_issue_summaries_for_series(series_cv, use_catalog=False)
    matching = [
        summary for summary in summaries
        if normalize_issue_number_text(summary.issue_number_text or format_issue_number(
            summary.issue_number
        )) == number and IssueType(summary.issue_type) in INDIVIDUAL_TYPES
    ]
    if len(matching) != 1:
        raise ValueError("Exact individual issue not found or ambiguous in Comic Vine")
    cv = int(matching[0].provider_id)
    if series is None:
        series = await service.upsert_series_metadata(db, series_cv, profile)
        series.monitored = False
    await service.upsert_issue_summaries(db, series, matching)
    await db.flush()
    issue = await db.scalar(select(Issue).where(Issue.comicvine_id == cv))
    if (not issue or issue.series_id != series.id or issue.series_id == sid
            or issue.issue_type not in INDIVIDUAL_TYPES
            or issue.effective_issue_number_text != number):
        raise ValueError("External issue identity conflicts with the local catalogue")
    return issue


async def resolve_pending(db, sid, ref):
    """Resolve exactly one missing mapped issue, never invent a provider ID.

    For a related volume, only catalog the explicitly referenced issue. Leave
    the series' monitoring unchanged; the operator reviews the resolved title
    before using the existing acquisition endpoint.
    """
    from pullbox.composition.services import build_metadata_service
    from pullbox.models.series import Series
    from .covers import norm

    if ref.get("series_name"):
        return await resolve_named_external(db, sid, ref)

    parent = await db.get(Series, sid)
    if not parent or not parent.comicvine_id:
        raise ValueError("Parent series has no Comic Vine identity")
    service = await build_metadata_service(db)
    cv = ref.get("comicvine_id")
    if cv:
        meta = (await service.prefetch_issue_metadata_batch([cv])).get(cv)
        if not meta or int(meta.provider_id) != cv:
            raise ValueError("Comic Vine did not confirm this issue ID")
        if ref.get("number") and str(meta.issue_number_text or meta.issue_number) != ref["number"]:
            raise ValueError("Comic Vine returned a different issue number")
        series_cv = int(meta.series_provider_id)
        profile = await service.get_series_metadata(series_cv, use_catalog=False)
        if int(profile.provider_id) != series_cv:
            raise ValueError("Comic Vine did not confirm the series identity")
        if series_cv != parent.comicvine_id and not norm(profile.title).startswith(
            norm(parent.title) + " "
        ):
            raise ValueError("Reference belongs to an unrelated series; edit the boundaries")
        summaries = await service.get_issue_summaries_for_series(series_cv, use_catalog=False)
        summary = next((s for s in summaries if int(s.provider_id) == cv), None)
        if summary is None:
            raise ValueError("Issue not found in its confirmed series catalogue")
        if IssueType(summary.issue_type) not in INDIVIDUAL_TYPES:
            raise ValueError("Collection editions cannot be acquired as issues")
        series = parent if series_cv == parent.comicvine_id else await db.scalar(
            select(Series).where(Series.comicvine_id == series_cv)
        )
        if series is None:
            series = await service.upsert_series_metadata(db, series_cv, profile)
            series.monitored = False
        if ref.get("series_id") and ref["series_id"] != series.id:
            raise ValueError("Reference belongs to a different local series")
        await service.upsert_issue_summaries(db, series, [summary])
    elif ref.get("series_id") == sid and ref.get("number"):
        from pullbox.core.issue_numbers import format_issue_number

        summaries = await service.get_issue_summaries_for_series(parent.comicvine_id, use_catalog=False)
        matching = [
            s for s in summaries
            if (s.issue_number_text or format_issue_number(s.issue_number)) == ref["number"]
            and IssueType(s.issue_type) == IssueType.ISSUE
        ]
        if len(matching) != 1:
            raise ValueError("Exact regular issue not yet in the provider catalogue")
        cv = int(matching[0].provider_id)
        await service.upsert_issue_summaries(db, parent, matching)
    else:
        raise ValueError("Missing exact issue reference")
    await db.flush()
    issue = await db.scalar(select(Issue).where(Issue.comicvine_id == cv))
    if not issue or issue.issue_type not in INDIVIDUAL_TYPES:
        raise ValueError("Individual issue could not be catalogued")
    return issue
