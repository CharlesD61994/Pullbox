"""Persistent intents and bounded reconciliation after imports and restarts."""

import asyncio
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext, suppress
from itertools import chain
from pathlib import Path
from typing import Any

import structlog
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm.exc import StaleDataError

from pullbox.config import PullboxSettings
from pullbox.models.creator import Creator, IssueCreator
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.library import LibraryFile, LibraryRoot
from pullbox.models.publisher import Publisher
from pullbox.models.series import Series
from pullbox.models.tpb import TPBPlan, TPBState

from .archive import CollectedIssue, assemble, checksum
from .automatic import reconcile as reconcile_automatic
from .covers import VERIFIED, discover, preview
from .maps import (
    Preferences,
    Record,
    Ref,
    build_key,
    catalog,
    digest,
    edition_key,
    effective_book,
    eligible,
    isbn_key,
    matches,
    preferences,
    put,
    reconcile_map,
    state,
)
from .ownership import identity, reconcile_individual_sources, recovered_source, valid_manifest
from .ownership import reconcile as reconcile_ownership
from .publication import source_path, sync_reader

log = structlog.get_logger(__name__)
progress: dict[str, int] = {}


async def snapshot(
    db: AsyncSession, book: Record, data_dir: Path | None = None
) -> tuple[list[Path | CollectedIssue], list[str]]:
    refs = book["issues"]
    await reconcile_individual_sources(db, refs)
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
        if ref["issue_id"] in by_id:
            i, name, f, base = by_id[ref["issue_id"]]
            path = source_path(f.file_path, base)
        else:
            i = await db.get(Issue, ref["issue_id"])
            if i is None or data_dir is None or i.manual_skip:
                raise ValueError("Required issue unavailable")
            # Do not silently bypass a disabled or ambiguous individual association.
            if await db.scalar(select(LibraryFile.id).where(LibraryFile.issue_id == i.id).limit(1)):
                raise ValueError("Individual source unavailable; review library association")
            if not matches(ref, identity(i)):
                raise ValueError("Issue identity changed. Review boundaries.")
            series = await db.get(Series, i.series_id)
            if series is None:
                raise ValueError("Required issue series unavailable")
            name = series.title
            path = await recovered_source(db, data_dir, i)
        if not matches(ref, identity(i)):
            raise ValueError("Issue identity changed. Review boundaries.")
        paths.append(path)
        labels.append(
            f"{name} #{i.issue_number_text}" + (f" [CV {i.comicvine_id}]" if i.comicvine_id else "")
        )
    return paths, labels


async def enrich(db: AsyncSession, sid: int, book: Record) -> Record:
    """Use existing catalog credits without changing the recorded edition or ownership."""
    fields = {
        k.lower(): k for k in ("Writer", "Penciller", "Inker", "Colorist", "Letterer", "Editor")
    }
    roles: dict[str, set[str]] = {}
    for role, creator in await db.execute(
        select(IssueCreator.role, Creator.name)
        .join(Creator)
        .where(IssueCreator.issue_id.in_([r["issue_id"] for r in book["issues"]]))
    ):
        field = fields.get(role.lower())
        if field:
            roles.setdefault(field, set()).add(creator)
    credits = {k: ", ".join(sorted(names)) for k, names in roles.items()}
    publisher = book["publisher"] or await db.scalar(
        select(Publisher.name)
        .join(Series, Series.publisher_id == Publisher.id)
        .where(Series.id == sid)
    )
    return {**book, "publisher": publisher, "creators": {**credits, **book["creators"]}}


def should_search(prefs: Preferences, book: Record, old: Record) -> bool:
    if old.get("queued"):
        return True
    if not prefs.discover:
        return False
    return not old or (
        prefs.retry
        and not old.get("file")
        and time.time() > old.get("next", 0)
        and old.get("tries", 0) < 4
    )


def selected_cover(prefs: Preferences, art: Record) -> str:
    if art.get("status") not in VERIFIED:
        art = art.get("previous", {})
    if prefs.embed and (prefs.apply or art.get("explicit")) and art.get("status") in VERIFIED:
        return str(art["file"])
    return ""


async def work(
    factory: async_sessionmaker[AsyncSession],
    settings: PullboxSettings,
    sid: int,
    series: str,
    b: Record,
    lane: str,
) -> bool | None:
    key = edition_key(sid, b) if lane == "cover" else build_key(sid, b)
    async with factory() as db:
        prefs = await preferences(db)
        if not prefs.enabled:
            return None
        root = settings.data_dir / prefs.staging
        row = await db.scalar(select(TPBState).where(TPBState.key == key))
        old = row.value if row else {}
        if lane == "cover":
            if not should_search(prefs, b, old):
                return None
            from .isbn import discover as discover_isbn

            effective = await effective_book(db, sid, b)
            isbn_only = bool(old.get("isbn_only"))
            supplied = bool(effective["isbn"])
            await db.commit()
            if not supplied and not old.get("url"):
                try:
                    info = await asyncio.wait_for(discover_isbn(series, effective), timeout=35)
                except Exception:
                    info = {"status": "ISBN provider unavailable"}
                # Store independently of boundaries and cover approval. Recheck
                # the exact edition still exists before persisting discovery.
                plan = await db.scalar(select(TPBPlan).where(TPBPlan.series_id == sid))
                if plan and any(edition_key(sid, item) == key for item in plan.books):
                    await put(db, isbn_key(sid, b), info)
                    await db.commit()
                if info.get("isbn"):
                    effective = {**effective, "isbn": info["isbn"]}
            if isbn_only:
                result = {k: v for k, v in old.items() if k not in {"queued", "isbn_only", "url"}}
                result.setdefault("status", "Cover missing")
                if row:
                    row.value = result
                    await db.commit()
                return bool(effective["isbn"] and not supplied)
            try:
                result = await discover(
                    factory, root, series, {**effective, "prefer_hd": True}, old.get("url", "")
                )
            except Exception:
                log.warning("tpb_cover_provider_failed", series_id=sid)
                result = {"status": "Provider unavailable"}
            if old.get("file") and (
                not result.get("file") or (old.get("status") in VERIFIED and not old.get("url"))
            ):
                result = {**old, "last_search": result["status"]}
                result.pop("url", None)
                result.pop("queued", None)
                result.pop("isbn_only", None)
            else:
                if result.get("status") not in VERIFIED:
                    result = preview(old, result)
                result.update(
                    staging=prefs.staging, tries=old.get("tries", 0) + 1, next=time.time() + 86400
                )
        else:
            if b["confidence"] == "estimated":
                return None
            art = await state(db, edition_key(sid, b))
            cover = selected_cover(prefs, art)
            effective = await effective_book(db, sid, b)
            changed = old.get("file") and (
                old.get("cover") != cover or old.get("isbn", b["isbn"]) != effective["isbn"]
            )
            if not (prefs.automatic or old.get("queued") or old.get("disassembled") or changed):
                return None
            signature = None
            try:
                paths, labels = await snapshot(db, b, settings.data_dir)
                existing = await valid_manifest(db, settings.data_dir, old.get("manifest", ""), {})
                published = Path(existing["_published"]) if "_published" in existing else None
                metadata = await enrich(db, sid, effective)
                await db.commit()
                source_hashes = await asyncio.to_thread(
                    lambda: [
                        (p.entry["source_name"], p.entry["source_sha256"])
                        if isinstance(p, CollectedIssue)
                        else (p.name, checksum(p))
                        for p in paths
                    ]
                )
                signature = digest(
                    [
                        series,
                        labels,
                        metadata["creators"],
                        metadata["publisher"],
                        metadata["isbn"],
                        source_hashes,
                        cover,
                        prefs.preserve,
                        prefs.verify_pages,
                        prefs.in_place,
                        prefs.staging,
                    ]
                )
                if (
                    not old.get("queued")
                    and old.get("signature") == signature
                    and not old.get("error")
                    and existing
                    and existing["archive"] == old.get("file")
                ):
                    return None
                if cover and art["staging"] != prefs.staging:
                    raise ValueError("Cover belongs to another staging directory")
                progress[key] = 0
                manifest: Record = {}
                name = await asyncio.to_thread(
                    assemble,
                    root,
                    series,
                    metadata,
                    paths,
                    labels,
                    cover,
                    prefs,
                    lambda i: progress.update({key: i}),
                    manifest=manifest,
                    published=published,
                )
                # Membership survives changes to the series map and later rebuilds.
                # Persist it in the same transaction as the new build record.
                manifest_key = "manifest:" + digest([sid, key, name])
                if published and name == existing["archive"]:
                    manifest["publication"] = existing["publication"]
                elif manifest.get("indexed") and existing.get("indexed") and not published:
                    # Artwork/ISBN discovery may finish while an initial transfer
                    # is waiting for a download. Track only known
                    # staging versions until their replacement is verified.
                    prior = [*existing.get("replaces", []), old["manifest"]]
                    manifest["replaces"] = list(
                        dict.fromkeys(k for k in prior if k != manifest_key)
                    )
                await put(
                    db,
                    manifest_key,
                    {**manifest, "series_id": sid, "build_key": key, "staging": prefs.staging},
                )
                result = dict(
                    file=name,
                    manifest=manifest_key,
                    signature=signature,
                    staging=prefs.staging,
                    cover=cover,
                    isbn=effective["isbn"],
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
            if await db.scalar(select(TPBState).where(TPBState.key == key)):
                return None
            db.add(TPBState(key=key, value=result))
        await db.commit()
        if lane == "cover":
            return result.get("status") in VERIFIED or bool(effective["isbn"] and not supplied)
        return False


@contextmanager
def import_notifications(wakeup: asyncio.Event) -> Iterator[None]:
    """Wake one worker per committed batch. Periodic reconciliation covers bulk SQL."""
    target = AsyncSession.sync_session_class
    loop = asyncio.get_running_loop()
    flag = f"tpb-import-{id(wakeup)}"

    def flushed(session: Any, _context: Any) -> None:
        for obj in chain(session.new, session.dirty, session.deleted):
            if isinstance(obj, (Issue, LibraryFile, LibraryRoot)):
                session.info[flag] = True
                break

    def committed(session: Any) -> None:
        if not session.in_nested_transaction() and session.info.pop(flag, False):
            loop.call_soon_threadsafe(wakeup.set)

    def rollback(session: Any) -> None:
        if not session.in_nested_transaction():
            session.info.pop(flag, None)

    hooks: dict[str, Callable[..., None]] = {
        "after_flush": flushed,
        "after_commit": committed,
        "after_rollback": rollback,
    }
    for name, hook in hooks.items():
        event.listen(target, name, hook)
    try:
        yield
    finally:
        for name, hook in hooks.items():
            event.remove(target, name, hook)


async def cycle(
    factory: async_sessionmaker[AsyncSession],
    settings: PullboxSettings,
    lane: str,
    build_signal: asyncio.Event | None = None,
) -> None:
    if lane == "build" and not settings.tpb_reader_root:
        await reconcile_automatic(factory, settings, build_signal, resume_only=True)
    async with factory() as db:
        prefs = await preferences(db)
        if not prefs.enabled:
            return
        plans = (await db.execute(select(TPBPlan, Series.title).join(Series))).all()
        if lane == "build":
            await reconcile_ownership(db, settings.data_dir)
            await reconcile_individual_sources(
                db, [r for plan, _ in plans for book in plan.books for r in book["issues"]]
            )
            # Include links to exact copies from older transfer journals.
            await db.commit()
            changed = False
            # Include missing row IDs after a catalogue refresh, but do not
            # reload every series and all of its library files on every tick.
            known_ids = {r["issue_id"] for plan, _ in plans for book in plan.books
                         for r in book["issues"] if r.get("issue_id") and r.get("comicvine_id")}
            existing_ids = set()
            ids = list(known_ids)
            for offset in range(0, len(ids), 500):
                existing_ids.update(await db.scalars(
                    select(Issue.id).where(Issue.id.in_(ids[offset:offset + 500]))
                ))
            for plan, _ in plans:
                refs = [r for b in plan.books for r in b["issues"]]
                if not any(r["issue_id"] is None or (r.get("comicvine_id") and r["issue_id"] not in existing_ids) for r in refs):
                    continue
                items = await catalog(
                    db, plan.series_id, [Ref(**r) for r in refs], data_dir=settings.data_dir
                )
                updated = await reconcile_map(db, plan.series_id, plan.books, items)
                if updated != plan.books:
                    plan.books = updated
                    changed = True
            if changed:
                await reconcile_individual_sources(
                    db, [r for plan, _ in plans for book in plan.books for r in book["issues"]]
                )
                await db.commit()
                plans = (await db.execute(select(TPBPlan, Series.title).join(Series))).all()
        # Batch preflight. Idle/manual volumes should not open a session each.
        jobs: list[tuple[int, str, Record]] = []
        for plan, series in plans:
            sid = plan.series_id
            keys = [fn(sid, b) for b in plan.books for fn in (edition_key, build_key, isbn_key)]
            records = dict(
                (
                    await db.execute(
                        select(TPBState.key, TPBState.value).where(TPBState.key.in_(keys))
                    )
                ).all()
            )
            automatic_items = None
            for book in plan.books:
                art = records.get(edition_key(sid, book), {})
                build = records.get(build_key(sid, book), {})
                if lane == "cover":
                    if not should_search(prefs, book, art):
                        continue
                elif build.get("disassembled") and not build.get("queued"):
                    if not prefs.in_place or (plan.mode or prefs.mode) in {"legacy", "issues"}:
                        continue
                elif any(r["issue_id"] is None for r in book["issues"]) or not (
                    (
                        build.get("file")
                        and not book["isbn"]
                        and records.get(isbn_key(sid, book), {}).get("isbn", "")
                        != build.get("isbn", "")
                    )
                    or prefs.automatic
                    or build.get("queued")
                    or (build.get("file") and build.get("cover") != selected_cover(prefs, art))
                ):
                    continue
                if (lane == "build" and prefs.automatic and not build.get("file")
                        and not build.get("queued") and not build.get("disassembled")):
                    # Announced trades can have catalogue entries before the issues
                    # are acquired. Do not report an assembly error for waiting books.
                    if automatic_items is None:
                        automatic_items = await catalog(db, sid, [
                            Ref(**r) for b in plan.books for r in b["issues"]
                        ], data_dir=settings.data_dir)
                    if not eligible(book, automatic_items):
                        continue
                jobs.append((sid, series, book))
    for sid, series, book in jobs:
        try:
            updated = await work(factory, settings, sid, series, book, lane)
            if updated and build_signal:
                build_signal.set()
        except StaleDataError:
            continue
        except Exception:
            log.exception("tpb_work_failed", series_id=sid)
    if lane == "build" and not settings.tpb_reader_root:
        from .publication import scan_in_place

        await reconcile_automatic(factory, settings, build_signal)
        async with factory() as db:
            prefs = await preferences(db)
            scan_requested = await scan_in_place(db, prefs, settings)
        from .komga_metadata import run as repair_komga_metadata

        if await repair_komga_metadata(factory, settings, prefs, scan_requested=scan_requested) and build_signal:
            build_signal.set()
    if lane == "build" and settings.tpb_reader_root:
        try:
            async with factory() as db:
                prefs = await preferences(db)
            if not prefs.enabled:
                return
            await sync_reader(factory, prefs, settings)
            report = {"status": "Reader synchronized"}
        except Exception as exc:
            report = {"status": "Publication failed: " + str(exc)[:180]}
        async with factory() as db:
            await put(db, "publication", report)
            await db.commit()


async def run(
    factory: async_sessionmaker[AsyncSession],
    settings: PullboxSettings,
    lane: str,
    wakeup: asyncio.Event,
    build_signal: asyncio.Event,
) -> None:
    # One local writer, one independent provider queue. Recover committed intents at boot.
    with import_notifications(wakeup) if lane == "build" else nullcontext():
        wakeup.set()
        while True:
            with suppress(TimeoutError):
                await asyncio.wait_for(wakeup.wait(), timeout=300)
            await asyncio.sleep(1)
            wakeup.clear()
            try:
                await cycle(factory, settings, lane, build_signal)
            except Exception:
                log.exception("tpb_reconciliation_failed", lane=lane)
