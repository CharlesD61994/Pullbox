"""Interactive TPB controls. Background work is signalled only after commit."""

import asyncio
from pathlib import Path
from typing import Any, Literal

import httpx
from fastapi import APIRouter, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse
from PIL import Image
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.exc import StaleDataError

from pullbox.api.deps import DbSession, InteractiveOperatorUser, Settings
from pullbox.models.series import Series, SeriesType
from pullbox.models.publisher import Publisher
from pullbox.models.tpb import TPBPlan, TPBState
from pullbox.services.tpb import covers, discovery, komga_metadata
from pullbox.services.tpb.archive import safe
from pullbox.services.tpb.covers import VERIFIED
from pullbox.services.tpb.maps import (
    Book,
    Draft,
    Preferences,
    Ref,
    Strict,
    addressed,
    acquisition_labels,
    assembly_blockers,
    book_key,
    build_key,
    catalog,
    digest,
    edition_key,
    eligible,
    isbn_key,
    matches,
    number_key,
    pending_match,
    reference_indexes,
    dump_ref,
    preferences,
    put,
    reconcile_map,
    reading_order,
    ref_label,
    resolve,
    slot,
    state,
)
from pullbox.services.tpb.publication import archive_filename
from pullbox.services.tpb.scan_guard import active_transfers
from pullbox.services.tpb.worker import progress

router = APIRouter(prefix="/tpb", tags=["TPB assembly"])


async def commit(db: AsyncSession, request: Request) -> None:
    try:
        await db.commit()
    except (IntegrityError, StaleDataError) as exc:
        raise HTTPException(409, "Changes detected. Reload and review again.") from exc
    for signal in getattr(request.app.state, "tpb_signals", []):
        signal.set()


async def enabled(db: AsyncSession) -> Preferences:
    prefs = await preferences(db)
    if not prefs.enabled:
        raise HTTPException(409, "Enable TPB assembly in Settings first.")
    return prefs


async def publication_status(db: AsyncSession, key: str, series_id: int | None = None) -> dict[str, Any]:
    row = await state(db, key)
    if key == "publication":
        return row
    # A large batch can contain thousands of paths. Keep polling responses small.
    result = {k: row[k] for k in ("phase", "status", "retry_after") if k in row}
    if series_id is not None:
        result["volumes"] = row.get("volume_reasons", {}).get(str(series_id), {})
    return result


@router.get("/settings")
async def get_preferences(
    _user: InteractiveOperatorUser, db: DbSession, settings: Settings
) -> dict[str, Any]:
    from pullbox.services.tpb.automatic import KEY
    from pullbox.services.tpb.maintenance import online_available

    prefs = await preferences(db)
    return dict(
        options=prefs,
        reader=settings.tpb_reader_root,
        online=online_available(settings),
        supervised=online_available(settings),  # Older clients use this capability flag.
        publication=await publication_status(db, KEY if prefs.in_place else "publication"),
    )


@router.put("/settings")
async def save_preferences(
    body: Preferences,
    _user: InteractiveOperatorUser,
    db: DbSession,
    settings: Settings,
    request: Request,
) -> Preferences:
    from pullbox.services.tpb.automatic import KEY
    from pullbox.services.tpb.maintenance import online_available

    if body.in_place and (
        not online_available(settings) or settings.tpb_reader_root
        or not settings.db_url.startswith("sqlite+aiosqlite:////")
    ):
        raise HTTPException(422, "In-place automation requires the standard POSIX server, local SQLite and no separate reader root.")
    if body.mode != "legacy" and not settings.tpb_reader_root and not body.in_place:
        raise HTTPException(422, "Configure a reader root or enable background in-place publication.")
    if body.komga and not all(
        (settings.tpb_komga_url, settings.tpb_komga_library, settings.tpb_komga_key)
    ):
        raise HTTPException(422, "Configure Komga URL, API key and library ID first.")
    if body.repair_komga_metadata and (not body.komga or not komga_metadata.configured(settings)):
        raise HTTPException(422, "Enable Komga scans and configure in-place Komga integration first.")
    old = await state(db, "settings")
    if (
        old
        and old["staging"] != body.staging
        and await db.scalar(select(TPBPlan.series_id).limit(1))
    ):
        raise HTTPException(409, "Staging is locked once boundaries exist.")
    pending = await state(db, KEY)
    if pending.get("phase") == "blocked" and body.in_place and body.enabled:
        # Preserve committed indices and the token of an interrupted action.
        # A changed revision or mode is rechecked before the next admission.
        await put(db, KEY, {**pending, "phase": "queued", "status": "Rechecking pending transfers"})
    await put(db, "settings", body.model_dump())
    await commit(db, request)
    return body


async def series_plan(db: AsyncSession, sid: int) -> TPBPlan:
    if not await db.get(Series, sid):
        raise HTTPException(404, "Series not found.")
    return await db.scalar(select(TPBPlan).where(TPBPlan.series_id == sid)) or TPBPlan(
        series_id=sid, revision=0, books=[]
    )


async def items_for(db: AsyncSession, p: TPBPlan) -> dict[int, dict[str, Any]]:
    return await catalog(db, p.series_id, [Ref(**r) for b in p.books for r in b["issues"]])


class MetadataRepairRequest(Strict):
    sid: int | None = None
    token: str


async def metadata_review(db: AsyncSession, settings: Settings, sid: int | None) -> dict[str, Any]:
    await enabled(db)
    if sid is not None:
        await series_plan(db, sid)
    try:
        return await komga_metadata.review(db, settings, sid)
    except httpx.HTTPStatusError as exc:
        raise HTTPException(502, f"Komga returned HTTP {exc.response.status_code} during metadata review.") from exc
    except httpx.HTTPError as exc:
        raise HTTPException(502, "Cannot reach Komga for metadata review.") from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    except (KeyError, TypeError) as exc:
        raise HTTPException(502, "Unexpected Komga catalogue response.") from exc


@router.get("/metadata/status")
async def metadata_status(_user: InteractiveOperatorUser, db: DbSession, settings: Settings) -> dict[str, Any]:
    return {
        "configured": komga_metadata.configured(settings),
        "manual": komga_metadata.public_status(await state(db, komga_metadata.KEY)),
        "automatic": komga_metadata.public_status(await state(db, komga_metadata.AUTO_KEY)),
    }


@router.get("/metadata/preview")
async def preview_metadata(
    _user: InteractiveOperatorUser, db: DbSession, settings: Settings, sid: int | None = None,
) -> dict[str, Any]:
    return komga_metadata.public_review(await metadata_review(db, settings, sid))


@router.post("/metadata/repair")
async def repair_metadata(
    body: MetadataRepairRequest, _user: InteractiveOperatorUser,
    db: DbSession, settings: Settings, request: Request,
) -> dict[str, Any]:
    plan = await metadata_review(db, settings, body.sid)
    if plan["token"] != body.token:
        raise HTTPException(409, "Metadata or files changed. Open a fresh preview.")
    if not plan["actions"]:
        raise HTTPException(409, "No matching metadata changes to apply.")
    try:
        await komga_metadata.queue(db, plan)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    await commit(db, request)
    return komga_metadata.public_status(await state(db, komga_metadata.KEY))


@router.get("/{sid}")
async def shelf(sid: int, _user: InteractiveOperatorUser, db: DbSession) -> dict[str, Any]:
    prefs = await preferences(db)
    if not prefs.enabled:
        return {"enabled": False}
    plan = await series_plan(db, sid)
    discovery_report = await state(db, discovery.key(sid))
    proposed_refs = [
        Ref(**r) for entry in discovery_report.get("proposals", [])
        if not discovery.rejected_candidate(entry["book"], discovery_report)
        for r in entry["book"]["issues"]
    ]
    if proposed_refs:
        items = await catalog(db, sid, [Ref(**r) for b in plan.books for r in b["issues"]] + proposed_refs)
    else:
        items = await items_for(db, plan)
    books = await reconcile_map(db, sid, plan.books, items)
    keys = [fn(sid, b) for b in books for fn in (edition_key, build_key, isbn_key)]
    records = dict(
        (await db.execute(select(TPBState.key, TPBState.value).where(TPBState.key.in_(keys)))).all()
    )
    transfers: dict[int, list[dict[str, Any]]] = {}
    for row in await active_transfers(db, sid):
        review = row["review"]
        if review["series_id"] != sid:
            continue
        transfers.setdefault(review["volume"], []).append(dict(
            phase=row["phase"],
            single_copy=bool(row.get("single_copy")),
            token=review["token"],
            destination=review["destination"],
            manifest=row.get("current_manifest", review["manifest"]),
            replacement_pending=bool(row.get("replacement_pending")),
            issue_count=len(review["sources"]),
        ))
    details = {}
    for b in books:
        key = build_key(sid, b)
        art = records.get(edition_key(sid, b), {})
        build = records.get(key, {})
        details[slot(b)] = dict(
            cover={k: v for k, v in art.items() if k not in ("url", "staging", "previous")},
            can_restore=bool(art.get("previous")),
            approved=art.get("status") in VERIFIED,
            build=build,
            isbn_info={"isbn": b["isbn"], "status": "ISBN supplied"} if b["isbn"] else records.get(isbn_key(sid, b), {}),
            transfers=transfers.get(book_key(b), []),
            published=any(tr["phase"] == "retired" for tr in transfers.get(book_key(b), []))
            and all(items.get(r["issue_id"], {}).get("tpb_owned") for r in b["issues"]),
            progress=progress.get(key),
            eligible=eligible(b, items),
            blockers=assembly_blockers(b, items),
            invalid=[
                r["issue_id"] for r in b["issues"] if not matches(r, items.get(r["issue_id"]))
            ],
        )
    return dict(
        enabled=True,
        items=items,
        details=details,
        books=books,
        revision=plan.revision,
        mode=plan.mode,
        default_mode=prefs.mode,
        in_place=prefs.in_place,
        batch=prefs.batch,
        discovery=discovery.public_report(discovery_report, sid, books, items),
        publication=await publication_status(db, "automatic-transfer" if prefs.in_place else "publication", sid),
    )


@router.post("/{sid}/discover")
async def discover_boundaries(
    sid: int, _user: InteractiveOperatorUser, db: DbSession, request: Request
) -> dict[str, Any]:
    """Queue a manual catalog check independently of automatic discovery."""
    await enabled(db)
    series = await db.get(Series, sid)
    if not series:
        raise HTTPException(404, "Series not found.")
    if series.series_type != SeriesType.STANDARD:
        raise HTTPException(422, "TPB discovery is available for standard comic series.")
    result = await discovery.enqueue(db, sid)
    await commit(db, request)
    return result


class RejectProposal(Strict):
    revision: int
    proposal_id: str


@router.post("/{sid}/discovery/reject")
async def reject_discovery_proposal(
    sid: int, body: RejectProposal, _user: InteractiveOperatorUser, db: DbSession, request: Request
) -> dict[str, Any]:
    await enabled(db)
    plan = await series_plan(db, sid)
    report = await state(db, discovery.key(sid))
    if body.revision != plan.revision or report.get("phase") in {"queued", "running"}:
        raise HTTPException(409, "Discovery changed. Reload before reviewing.")
    entry = next(
        (p for p in report.get("proposals", []) if discovery.proposal_id(p["book"]) == body.proposal_id),
        None,
    )
    if not entry:
        raise HTTPException(404, "Suggestion no longer available.")
    book = entry["book"]
    rejected = set(report.get("rejected", []))
    rejected.add(body.proposal_id)
    # Rejecting an unrelated edition is durable. Keeping an existing book
    # dismisses only the proposed replacement contents, not the edition itself.
    if not any(slot(b) == slot(book) for b in plan.books) and book.get("isbn"):
        rejected.add("isbn:" + book["isbn"])
    await put(db, discovery.key(sid), {**report, "rejected": sorted(rejected)})
    await commit(db, request)
    return {"rejected": True}


class LocalReferenceLookup(Strict):
    ref: Ref


@router.post("/{sid}/boundaries/local")
async def lookup_local_boundary_issue(
    sid: int, body: LocalReferenceLookup, _user: InteractiveOperatorUser,
    db: DbSession, settings: Settings,
) -> dict[str, Any]:
    """Search only the local catalogue; never acquire, create or remap an issue."""
    from pullbox.services.tpb.series_identity import name_key

    await enabled(db)
    await series_plan(db, sid)
    ref = dump_ref(body.ref)
    if not ref.get("series_name") or not ref.get("number") or any(
        ref.get(key) for key in ("issue_id", "series_id", "comicvine_id")
    ):
        raise HTTPException(422, "Provide an external series name and issue number.")
    items = await catalog(db, sid, [body.ref], data_dir=settings.data_dir)
    candidates = {
        i: item for i, item in items.items()
        if name_key(ref["series_name"]) in item.get("external_candidates", [])
        and number_key(item["number"]) == number_key(ref["number"])
    }
    match = pending_match(ref, sid, *reference_indexes(sid, items), items)
    if match:
        candidates[match["issue_id"]] = items[match["issue_id"]]
    return {"match": match, "items": candidates}


class ISBNLookup(Strict):
    isbn: str


@router.post("/{sid}/boundaries/isbn")
async def lookup_boundary_isbn(
    sid: int, body: ISBNLookup, _user: InteractiveOperatorUser, db: DbSession, settings: Settings
) -> dict[str, Any]:
    """Read-only, exact-ISBN lookup for a manual boundary draft."""
    from pullbox.services.tpb import catalog_scan, discovery_sources as src
    from pullbox.services.tpb.series_identity import is_parent, name_key, split_title

    await enabled(db)
    series = await db.get(Series, sid)
    if not series or series.series_type != SeriesType.STANDARD:
        raise HTTPException(404, "Standard series not found.")
    try:
        code = Book(title="ISBN lookup", isbn=body.isbn).isbn
        if not code:
            raise ValueError("Enter an ISBN.")
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    publisher = await db.scalar(select(Publisher.name).where(Publisher.id == series.publisher_id))
    if not publisher:
        raise HTTPException(422, "Set the series publisher before looking up an ISBN.")
    title, year = series.title, series.year_start or split_title(series.title).year
    # Do not keep a database read transaction open during the catalogue calls.
    await db.rollback()
    products, diagnostics = await catalog_scan.lookup_isbn(title, publisher, year, code)
    series = await db.get(Series, sid)
    if not series or series.title != title or (series.year_start or split_title(series.title).year) != year:
        raise HTTPException(409, "Series changed during lookup.")
    plan = await series_plan(db, sid)
    options = []
    for product in products:
        if any(
            src.primary_segment(title, seg.series) and year and split_title(seg.series).year
            and split_title(seg.series).year != year for seg in product.segments
        ) or (year and product.published.year < year):
            diagnostics.append("ISBN belongs to a different series run.")
            continue
        try:
            refs = await discovery.references(db, sid, title, product)
            items = await catalog(db, sid, refs, data_dir=settings.data_dir)
            confirmed = product.run_confirmed or any(
                is_parent(seg.series, series) and year and split_title(seg.series).year == year
                for seg in product.segments
            )
            book = resolve(Draft(books=[Book(
                volume=product.volume, title=product.title, isbn=code, publisher=publisher,
                published=product.published, publisher_cover=product.cover,
                confidence="estimated", evidence=f"ISBN lookup: {product.source}; contents: {product.content}",
                issues=refs,
            )]), sid, items)[0]
            others = [b for b in plan.books if b.get("isbn") != code]
            matched_ids = {r["issue_id"] for r in book["issues"] if r["issue_id"] is not None}
            pending = [(name_key(r["series_name"]), number_key(r["number"]))
                       for r in book["issues"] if r.get("series_name")]
            relevant_items = {
                i: item for i, item in items.items()
                if i in matched_ids or any(
                    name in item.get("external_candidates", [])
                    and number_key(item["number"]) == number for name, number in pending
                )
            }
            options.append({
                "book": book, "items": relevant_items, "run_confirmed": bool(confirmed),
                "position": 1 + sum(reading_order(b, sid, items) < reading_order(book, sid, items) for b in others),
                "conflicts": discovery.overlap_details(book, others),
            })
        except (ValueError, TypeError) as exc:
            diagnostics.append(str(exc)[:180])
    return {"isbn": code, "options": options, "diagnostics": list(dict.fromkeys(diagnostics))[:12]}


@router.post("/{sid}/boundaries")
async def boundaries(
    sid: int,
    body: Draft,
    _user: InteractiveOperatorUser,
    db: DbSession,
    settings: Settings,
    request: Request,
) -> dict[str, Any]:
    await enabled(db)
    plan = await series_plan(db, sid)
    if plan.revision != body.revision:
        raise HTTPException(409, "This map changed. Reload it before editing.")
    if body.mode not in {None, "legacy"} and not settings.tpb_reader_root and not (await preferences(db)).in_place:
        raise HTTPException(422, "Configure a reader directory or background in-place publication first.")
    refs = [r for b in body.books for r in b.issues]
    if len(refs) > 5000:
        raise HTTPException(422, "Maximum 5,000 issue references per map.")
    items = await catalog(db, sid, refs, data_dir=settings.data_dir)
    try:
        books = resolve(body, sid, items)
        for b in books:
            if b["publisher_cover"]:
                covers.allowed(b["publisher_cover"])
    except (ValueError, httpx.InvalidURL) as exc:
        raise HTTPException(422, str(exc)) from exc
    token = digest([sid, body.revision, body.mode, books, *body.reviewed_proposals])
    if not body.token:
        return dict(books=books, token=token, items=items)
    if token != body.token:
        raise HTTPException(409, "Preview is stale. Review assignments again.")
    # A live in-place artifact is immutable until its journal is restored.
    # Unrelated books and future boundaries may still be edited.
    old_by_volume = {book_key(b): b for b in plan.books}
    new_by_volume = {book_key(b): b for b in books}
    for row in await active_transfers(db, sid):
        review = row["review"]
        if review["series_id"] == sid and (
            old_by_volume.get(review["volume"]) != new_by_volume.get(review["volume"])
        ):
            raise HTTPException(409, "Restore the transferred TPB before changing its boundaries.")
    if plan.books != books:
        await discovery.remember_boundaries(db, sid, list(plan.books), books)
    if body.reviewed_proposals:
        report = await state(db, discovery.key(sid))
        rejected = set(report.get("rejected", []))
        for entry in report.get("proposals", []):
            proposed = entry["book"]
            decision = discovery.proposal_id(proposed)
            if decision not in body.reviewed_proposals:
                continue
            saved = next((b for b in books if slot(b) == slot(proposed)), None)
            if saved and not discovery.compatible_existing(saved, proposed):
                # The user explicitly reviewed and edited these contents.
                # Dismiss only this version, never suppress a whole ISBN.
                rejected.add(decision)
        if rejected != set(report.get("rejected", [])):
            await put(db, discovery.key(sid), {**report, "rejected": sorted(rejected)})
    plan.books = books
    plan.mode = body.mode
    db.add(plan)
    await commit(db, request)
    return {"revision": plan.revision}


@router.get("/{sid}/transfer/{volume}/preview")
async def preview_transfer(
    sid: int, volume: int, _user: InteractiveOperatorUser, db: DbSession, settings: Settings
) -> dict[str, Any]:
    """Read-only preview for background publication or offline maintenance."""
    from pullbox.services.tpb.transfer import preview

    await enabled(db)
    try:
        return await preview(db, settings, sid, volume)
    except (ValueError, OSError) as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/{sid}/transfer-series/preview")
async def preview_series_transfer(
    sid: int, mode: Literal["legacy", "issues", "tpbs", "latest"],
    _user: InteractiveOperatorUser, db: DbSession, settings: Settings,
) -> dict[str, Any]:
    from pullbox.services.tpb.series_transfer import preview

    await enabled(db)
    try:
        return await preview(db, settings, sid, mode)
    except (ValueError, OSError) as exc:
        raise HTTPException(409, str(exc)) from exc


class SearchSelection(Strict):
    revision: int
    volume: int
    positions: list[int] | None = None


@router.post("/{sid}/prepare-issues")
async def prepare_issues(
    sid: int, body: SearchSelection, _user: InteractiveOperatorUser,
    db: DbSession, request: Request,
) -> dict[str, Any]:
    """Resolve reviewed boundary references and return missing native targets only."""
    from pullbox.models.issue import Issue
    from pullbox.services.search_targets import arc_issue_acquisition_filter
    from pullbox.services.tpb.ownership import reconcile_individual_sources
    from pullbox.services.tpb.acquisition import (
        INDIVIDUAL_TYPES,
        acquisition_blocker,
        resolve_pending,
    )

    await enabled(db)
    plan = await series_plan(db, sid)
    if plan.revision != body.revision:
        raise HTTPException(409, "Map changed. Reload first.")
    book = next((b for b in plan.books if addressed(b, body.volume)), None)
    if not book:
        raise HTTPException(404, "TPB not found.")
    refs = book["issues"]
    positions = list(range(len(refs))) if body.positions is None else list(dict.fromkeys(body.positions))
    if not positions or any(n < 0 or n >= len(refs) for n in positions):
        raise HTTPException(422, "Select valid issues from this TPB.")
    items = await items_for(db, plan)
    mapped = await reconcile_map(db, sid, plan.books, items)
    refs = next(b["issues"] for b in mapped if addressed(b, body.volume))
    await reconcile_individual_sources(db, refs)
    targets, notices = [], []
    prepared = set()
    for n in positions:
        ref = refs[n]
        label = ref_label(ref)
        item = items.get(ref["issue_id"])
        pending = ref["issue_id"] is None
        if item and item["owned"] and matches(ref, item):
            continue
        try:
            if pending:
                async with db.begin_nested():
                    issue = await resolve_pending(db, sid, ref)
                issue_id = issue.id
            else:
                if not matches(ref, item):
                    raise ValueError("Mapping needs review")
                issue_id = ref["issue_id"]
                issue = await db.get(Issue, issue_id)
            if not issue or issue.issue_type not in INDIVIDUAL_TYPES:
                raise ValueError("Not an individual issue")
            if issue.manual_skip:
                raise ValueError("Explicitly skipped; remove the manual skip first")
            if await acquisition_blocker(db, issue_id):
                raise ValueError("Already collected or acquisition blocked")
            allowed = await db.scalar(select(Issue.id).where(
                Issue.id == issue_id, arc_issue_acquisition_filter()
            ))
            if not allowed:
                from pullbox.models.library import LibraryFile
                from pullbox.models.issue import IssueStatus

                if await db.scalar(select(LibraryFile.id).where(
                    LibraryFile.issue_id == issue_id
                ).limit(1)):
                    raise ValueError("Library file already associated; check ownership or mapping")
                activity = (await acquisition_labels(db, {issue_id})).get(issue_id)
                if activity:
                    raise ValueError(activity + " — see Downloads or Interventions")
                if issue.status == IssueStatus.DOWNLOADING:
                    raise ValueError("No active download record — status needs recovery")
                raise ValueError("Already owned, not released, or not eligible")
            series = await db.get(Series, issue.series_id)
            if issue_id not in prepared:
                targets.append(dict(issue_id=issue_id, number=issue.effective_issue_number_text,
                                    title=issue.title, series=series.title, year=series.year_start,
                                    review=pending, position=n))
                prepared.add(issue_id)
        except Exception as exc:
            notices.append(f"{label}: {str(exc)[:180]}")
    # Hydrate only exact identities now present, with the normal version check.
    refreshed = await items_for(db, plan)
    updated = await reconcile_map(db, sid, plan.books, refreshed)
    final = next(b["issues"] for b in updated if addressed(b, body.volume))
    confirmed = []
    for target in targets:
        if final[target.pop("position")]["issue_id"] == target["issue_id"]:
            confirmed.append(target)
        else:
            notices.append("Ambiguous or overlapping catalogue match. Check the boundaries.")
    targets = confirmed
    if updated != plan.books:
        plan.books = updated
    await commit(db, request)
    return {"targets": targets, "notices": notices, "revision": plan.revision}


class Action(Strict):
    action: Literal["assemble", "find", "find_isbn", "approve", "restore"]
    revision: int
    volume: int | None = None
    url: str = ""
    file: str = ""


@router.post("/{sid}/actions")
async def actions(
    sid: int, body: Action, _user: InteractiveOperatorUser, db: DbSession, request: Request
) -> dict[str, int]:
    prefs = await enabled(db)
    plan = await series_plan(db, sid)
    if plan.revision != body.revision:
        raise HTTPException(409, "Map changed. Reload first.")
    if body.volume is None and (
        not prefs.batch or body.action in {"approve", "restore"} or body.url
    ):
        raise HTTPException(422, "Select one TPB.")
    if body.url:
        try:
            covers.allowed(body.url)
        except (ValueError, httpx.InvalidURL) as exc:
            raise HTTPException(
                422, "Unsupported HTTPS cover host. Upload an image instead."
            ) from exc
    items = await items_for(db, plan)
    count = 0
    for b in plan.books:
        if body.volume is not None and not addressed(b, body.volume):
            continue
        if body.action == "assemble":
            blockers = assembly_blockers(b, items)
            if blockers:
                if body.volume is not None:
                    raise HTTPException(422, "; ".join(blockers))
                continue
            key = build_key(sid, b)
            old = await state(db, key)
            await put(db, key, {**old, "queued": True, "status": "Queued", "error": False})
        else:
            key = edition_key(sid, b)
            old = await state(db, key)
            if body.action == "restore":
                if not old.get("previous") or old.get("file") != body.file:
                    raise HTTPException(409, "Preview changed. Review it again.")
                await put(db, key, old["previous"])
            elif body.action == "approve":
                if not body.file or old.get("file") != body.file:
                    raise HTTPException(409, "Cover changed. Review it again.")
                await put(
                    db,
                    key,
                    {
                        **{k: v for k, v in old.items() if k not in {"previous", "url"}},
                        "queued": False,
                        "explicit": True,
                        "status": "Existing cover manually approved",
                    },
                )
            else:
                if body.action == "find_isbn":
                    if b["isbn"] or (await state(db, isbn_key(sid, b))).get("isbn"):
                        continue
                    await put(db, key, {**old, "queued": True, "isbn_only": True, "url": ""})
                else:
                    if body.volume is None and old.get("file") and (
                        b["isbn"] or (await state(db, isbn_key(sid, b))).get("isbn")
                    ):
                        continue
                    await put(db, key, {**old, "queued": True, "isbn_only": False, "url": body.url})
        count += 1
    if not count:
        raise HTTPException(
            422, "No eligible TPBs. Check ownership, mapping, ISBN or collection ID."
        )
    await commit(db, request)
    return {"queued": count}


@router.post("/{sid}/cover/{volume}")
async def upload(
    sid: int,
    volume: int,
    revision: int,
    file: UploadFile,
    _user: InteractiveOperatorUser,
    db: DbSession,
    settings: Settings,
    request: Request,
) -> dict[str, Any]:
    prefs = await enabled(db)
    plan = await series_plan(db, sid)
    b = next((b for b in plan.books if addressed(b, volume)), None)
    if not b or plan.revision != revision:
        raise HTTPException(409, "Reload this TPB first.")
    data = await file.read(covers.LIMIT + 1)
    try:
        result = await asyncio.to_thread(
            covers.candidate, settings.data_dir / prefs.staging, data, "Upload"
        )
    except (ValueError, OSError, Image.DecompressionBombError) as exc:
        raise HTTPException(
            422, "Invalid cover. Use a detailed JPEG, PNG or WebP up to 20 MiB."
        ) from exc
    key = edition_key(sid, b)
    await put(db, key, covers.preview(await state(db, key), dict(result, staging=prefs.staging)))
    await commit(db, request)
    return result


@router.get("/{sid}/file/{volume}/{kind}")
async def media(
    sid: int,
    volume: int,
    kind: Literal["thumb", "cover", "cbz"],
    v: str,
    _user: InteractiveOperatorUser,
    db: DbSession,
    settings: Settings,
) -> FileResponse:
    await enabled(db)
    p = await series_plan(db, sid)
    b = next((x for x in p.books if addressed(x, volume)), None)
    if b:
        record = await state(db, (build_key if kind == "cbz" else edition_key)(sid, b))
        name = record.get("thumb" if kind == "thumb" else "file")
        if name and name == v:
            path = safe(settings.data_dir / record["staging"], name)
            if kind == "cbz":
                from pullbox.services.tpb.ownership import valid_manifest

                manifest = await valid_manifest(
                    db, settings.data_dir, record.get("manifest", ""), {}
                )
                if manifest.get("archive") != name:
                    raise HTTPException(404, "Verified TPB not available.")
                if "_published" in manifest:
                    path = Path(manifest["_published"])
            if path.is_file():
                return FileResponse(
                    path,
                    headers={"Cache-Control": "private, max-age=31536000, immutable"},
                    filename=(
                        f"TPB-{sid}-{b['volume']}.cbz" if b.get("volume") else archive_filename(b)
                    ) if kind == "cbz" else None,
                )
    raise HTTPException(404, "File not available.")
