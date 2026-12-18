"""Repair Komga's catalogue, without rewriting any library archive.

Only match the configured library by exact relative path and byte size. Never
change reading progress, series metadata, deleted entries or TPB archives.
"""

import math
import time
from collections import Counter
from pathlib import Path, PurePosixPath
from urllib.parse import quote, unquote, urlsplit

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from pullbox.config import PullboxSettings
from pullbox.models.issue import Issue, IssueStatus, IssueType
from pullbox.models.library import LibraryFile, LibraryRoot
from pullbox.models.series import Series

from .maps import Preferences, Record, digest, put, state
from .scan_guard import reserved_paths

KEY = "komga-issue-metadata"
AUTO_KEY = "komga-issue-metadata-auto"
BATCH = 50
INDIVIDUAL = (IssueType.ISSUE, IssueType.ANNUAL, IssueType.SPECIAL, IssueType.ONE_SHOT)


def configured(settings: PullboxSettings) -> bool:
    return bool(
        settings.tpb_komga_url and settings.tpb_komga_key
        and settings.tpb_komga_library and not settings.tpb_reader_root
    )


def remote_path(value: str) -> PurePosixPath:
    if value.startswith("file:"):
        url = urlsplit(value)
        if url.netloc or url.query or url.fragment:
            raise ValueError("Invalid Komga file URL")
        value = unquote(url.path)
    path = PurePosixPath(value)
    if not path.is_absolute() or ".." in path.parts or "\x00" in value:
        raise ValueError("Invalid Komga file path")
    return path


def patch_for(expected: Record, metadata: Record, *, manual: bool) -> tuple[Record, bool]:
    patch: Record = {}
    conflict = False
    for field, value in expected.items():
        lock = field + "Lock"
        if metadata.get(lock) is True and metadata.get(field) != value and not manual:
            conflict = True
            continue
        if metadata.get(field) != value or metadata.get(lock) is not True:
            patch[field] = value
            patch[lock] = True
    return patch, conflict


def local_identity(path: Path, root: Path) -> Record | None:
    try:
        if not path.is_relative_to(root) or path.resolve(strict=True) != path or not path.is_file():
            return None
        info = path.stat()
        return {"size": info.st_size, "mtime": info.st_mtime_ns, "inode": info.st_ino,
                "device": info.st_dev}
    except (OSError, RuntimeError):
        return None


async def candidates(db: AsyncSession, settings: PullboxSettings, sid: int | None) -> list[Record]:
    root = settings.library_root.resolve()
    query = (
        select(Issue, LibraryFile, Series.title)
        .select_from(Issue)
        .join(Series)
        .join(LibraryFile, LibraryFile.issue_id == Issue.id)
        .join(LibraryRoot)
        .where(
            Issue.status == IssueStatus.OWNED,
            Issue.issue_type.in_(INDIVIDUAL),
            LibraryRoot.enabled.is_(True),
            LibraryRoot.path == str(root),
        )
    )
    if sid is not None:
        query = query.where(Issue.series_id == sid)
    rows = (await db.execute(query.order_by(Issue.series_id, Issue.issue_number, Issue.id))).all()
    counts = Counter(issue.id for issue, _, _ in rows)
    reserved = await reserved_paths(db)
    result = []
    for issue, source, name in rows:
        if counts[issue.id] != 1 or not math.isfinite(issue.issue_number):
            continue
        path = Path(source.file_path)
        # TPB files are never individual targets, even if erroneously associated.
        if path in reserved or path.name.lower().startswith("tpb ") or path.suffix.lower() not in {
            ".cbz", ".cbr", ".cb7", ".cbt", ".pdf", ".epub"
        }:
            continue
        identity = local_identity(path, root)
        if identity is None or identity["size"] != source.file_size:
            continue
        expected: Record = {
            "number": issue.effective_issue_number_text,
            "numberSort": issue.issue_number,
        }
        if issue.title and issue.title.strip():
            expected["title"] = issue.title.strip()
        result.append({
            "issue_id": issue.id, "series_id": issue.series_id,
            "series": name, "path": str(path.relative_to(root)),
            "identity": identity, "expected": expected,
        })
    return result


def client_for(settings: PullboxSettings) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=settings.tpb_komga_url.rstrip("/") + "/",
        headers={"X-API-Key": settings.tpb_komga_key},
        timeout=15,
        trust_env=False,
    )


async def catalogue(client: httpx.AsyncClient, library: str) -> tuple[PurePosixPath, bool, dict]:
    response = await client.get("api/v1/libraries")
    response.raise_for_status()
    entry = next((e for e in response.json() if e.get("id") == library), None)
    if entry is None or entry.get("unavailable"):
        raise ValueError("Configured Komga library is missing or unavailable")
    root = remote_path(entry["root"])
    index: dict[str, Record | None] = {}
    # Paginate so a large comics library cannot create an unbounded response.
    for page in range(1000):
        params = {"page": page, "size": 200, "sort": "id,asc"}
        response = await client.post(
            "api/v1/books/list", params=params,
            json={"condition": {"libraryId": {"operator": "is", "value": library}}},
        )
        if response.status_code in {404, 405}:
            response = await client.get(
                "api/v1/books", params={**params, "library_id": library}
            )
        response.raise_for_status()
        data = response.json()
        for book in data["content"]:
            if book.get("libraryId") != library or book.get("deleted") is not False:
                continue
            try:
                relative = str(remote_path(book["url"]).relative_to(root))
            except (ValueError, KeyError, TypeError):
                continue
            index[relative] = None if relative in index else book
        if data.get("last") or page + 1 >= data.get("totalPages", 1):
            return root, bool(entry.get("emptyTrashAfterScan")), index
    raise ValueError("Komga library exceeds safety limit")


def actions_for(items: list[Record], index: dict, *, manual: bool) -> tuple[list[Record], int, int]:
    actions = []
    unmatched = conflicts = 0
    for item in items:
        book = index.get(item["path"])
        if not book or book.get("sizeBytes") != item["identity"]["size"]:
            unmatched += 1
            continue
        metadata = book.get("metadata", {})
        patch, conflict = patch_for(item["expected"], metadata, manual=manual)
        conflicts += int(conflict)
        if patch:
            actions.append({
                **item, "book_id": book["id"], "patch": patch,
                "before": {key: metadata.get(key) for key in patch},
            })
    return actions, unmatched, conflicts


async def review(
    db: AsyncSession, settings: PullboxSettings, sid: int | None, *, manual: bool = True
) -> Record:
    if not configured(settings):
        raise ValueError("Configure the in-place Komga URL, API key and library ID first")
    items = await candidates(db, settings, sid)
    await db.commit()
    async with client_for(settings) as client:
        _, trash, index = await catalogue(client, settings.tpb_komga_library)
    actions, unmatched, conflicts = actions_for(items, index, manual=manual)
    return {
        "sid": sid, "actions": actions, "checked": len(items),
        "unmatched": unmatched, "conflicts": conflicts, "trash": trash,
        "token": digest({"sid": sid, "actions": actions}),
    }


def public_review(plan: Record) -> Record:
    return {
        key: plan[key] for key in ("sid", "checked", "unmatched", "conflicts", "trash", "token")
    } | {
        "count": len(plan["actions"]),
        "sample": [
            {key: action[key] for key in ("series", "expected", "patch", "before")}
            for action in plan["actions"][:20]
        ],
    }


def public_status(job: Record) -> Record:
    return {key: job[key] for key in
            ("phase", "status", "sid", "total", "done", "skipped", "failed", "unmatched", "trash", "conflicts")
            if key in job}


async def queue(db: AsyncSession, plan: Record) -> None:
    old = await state(db, KEY)
    if old.get("phase") in {"queued", "running"}:
        raise ValueError("A Komga metadata repair is already running")
    await put(db, KEY, {
        "phase": "queued", "sid": plan["sid"], "actions": plan["actions"],
        "total": len(plan["actions"]), "done": 0, "skipped": 0, "failed": 0,
        "unmatched": plan["unmatched"], "trash": plan["trash"],
        "token": plan["token"], "status": "Komga metadata repair queued",
    })


async def apply_action(
    client: httpx.AsyncClient, settings: PullboxSettings, root: PurePosixPath,
    action: Record, current: Record | None,
) -> str:
    # Recheck authoritative local catalogue and inode before contacting Komga.
    if not current or any(current[key] != action[key] for key in ("path", "identity", "expected")):
        return "skipped"
    url = "api/v1/books/" + quote(action["book_id"], safe="")
    response = await client.get(url)
    if response.status_code == 404:
        return "skipped"
    response.raise_for_status()
    book = response.json()
    if (
        book.get("libraryId") != settings.tpb_komga_library or book.get("deleted") is not False
        or book.get("sizeBytes") != action["identity"]["size"]
        or remote_path(book["url"]) != root / action["path"]
    ):
        return "skipped"
    metadata = book.get("metadata", {})
    if all(metadata.get(key) == value for key, value in action["patch"].items()):
        return "done"  # Idempotent after a restart.
    if any(metadata.get(key) != value for key, value in action["before"].items()):
        return "skipped"  # A concurrent manual edit or scan changed the preview.
    if local_identity(settings.library_root.resolve() / action["path"],
                      settings.library_root.resolve()) != action["identity"]:
        return "skipped"
    response = await client.patch(url + "/metadata", json=action["patch"])
    response.raise_for_status()
    return "done"


async def run(
    factory: async_sessionmaker[AsyncSession], settings: PullboxSettings, prefs: Preferences,
    *, scan_requested: bool = False,
) -> bool:
    """One bounded batch; return whether a manual job has further queued work."""
    async with factory() as db:
        job = dict(await state(db, KEY))
        manual = job.get("phase") in {"queued", "running"}
        if not configured(settings) or not prefs.enabled:
            if manual:
                await put(db, KEY, {**job, "phase": "failed", "status": "Komga repair is not configured"})
                await db.commit()
            return False
        if manual:
            key = KEY
        elif prefs.repair_komga_metadata and prefs.komga:
            key = AUTO_KEY
            job = dict(await state(db, key))
            if not scan_requested and time.time() < job.get("next", 0):
                return False
            # Automatic repair respects existing manual locks and only runs in
            # this worker lane, after publication, at most once per five minutes.
            try:
                plan = await review(db, settings, None, manual=False)
            except (httpx.HTTPError, ValueError, KeyError, TypeError):
                await put(db, key, {"phase": "failed", "status": "Komga metadata review failed; will retry",
                                    "next": time.time() + 300})
                await db.commit()
                return False
            job = {
                "phase": "running", "actions": plan["actions"], "total": len(plan["actions"]),
                "done": 0, "skipped": 0, "failed": 0, "sid": None,
                "unmatched": plan["unmatched"], "trash": plan["trash"], "conflicts": plan["conflicts"],
            }
        else:
            return False
        current = {item["issue_id"]: item for item in await candidates(db, settings, job.get("sid"))}
        if manual:
            await put(db, key, {**job, "phase": "running"})
        await db.commit()
        try:
            async with client_for(settings) as client:
                response = await client.get("api/v1/libraries")
                response.raise_for_status()
                entry = next((e for e in response.json() if e.get("id") == settings.tpb_komga_library), None)
                if not entry or entry.get("unavailable"):
                    raise ValueError("Komga library unavailable")
                root = remote_path(entry["root"])
                for action in job["actions"][:BATCH]:
                    try:
                        result = await apply_action(client, settings, root, action, current.get(action["issue_id"]))
                    except httpx.HTTPStatusError as exc:
                        if exc.response.status_code in {401, 403}:
                            raise
                        result = "failed"
                    except (httpx.HTTPError, ValueError, KeyError, TypeError):
                        result = "failed"
                    job[result] += 1
                job["actions"] = job["actions"][BATCH:]
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            job["phase"] = "failed"
            job["status"] = (
                "Komga denied access: use an administrator API key"
                if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in {401, 403}
                else "Komga metadata repair failed; review and retry"
            )
            job["next"] = time.time() + 300
            await put(db, key, job)
            await db.commit()
            return False
        more = manual and bool(job["actions"])
        job["phase"] = "queued" if more else "attention" if (
            job["failed"] or job["skipped"] or job["unmatched"] or job["actions"] or job.get("conflicts")
        ) else "complete"
        job["status"] = (
            f'{job["done"]}/{job["total"]} repaired · {job["skipped"]} changed/skipped · '
            f'{job["failed"]} failed · {job["unmatched"]} not matched'
        )
        if job.get("conflicts"):
            job["status"] += f' · {job["conflicts"]} existing locks need manual review'
        if not manual:
            job["next"] = time.time() + 300
            job["actions"] = []  # Next cycle rechecks the current remote catalogue.
        await put(db, key, job)
        await db.commit()
        return more
