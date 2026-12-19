"""Conservative edition matching. Unproven artwork stays in review."""

import asyncio
import io
import json
import re
import time
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
from PIL import Image, ImageChops, ImageFilter, ImageOps, ImageStat
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from pullbox.core.archive import ArchiveReader
from pullbox.core.comicvine_key import get_comicvine_api_key
from pullbox.models.issue import Issue, IssueType
from pullbox.models.library import LibraryFile, LibraryRoot
from pullbox.providers.metadata.comicvine import ComicVineError, ComicVineProvider
from pullbox.services.import_provider_cache import build_persistent_import_metadata_provider

from .archive import pages, stamp, store
from .maps import Record

LIMIT = 20 * 1024**2
HOSTS = {
    "covers.openlibrary.org",
    "openlibrary.org",
    "books.google.com",
    "books.googleusercontent.com",
    "www.googleapis.com",
    "images.penguinrandomhouse.com",
    "images.randomhouse.com",
    "prh.imgix.net",
    "comicvine.gamespot.com",
    "comicvine1.cbsistatic.com",
    "www.dc.com",
    "cdn.marvel.com",
    "i.annihil.us",
    "imagecomics.com",
    "www.darkhorse.com",
    "archive.org",
}
_cooldown: dict[str, float] = {}
_last_request: dict[str, float] = {}
DISTRIBUTED = {"dark horse comics", "marvel", "marvel comics", "dc comics", "idw publishing"}
VERIFIED = {
    "Official cover verified",
    "Existing cover verified",
    "Existing cover manually approved",
}


def allowed(url: str) -> httpx.URL:
    u = httpx.URL(url)
    if u.scheme != "https" or u.host not in HOSTS or u.userinfo or u.port not in {None, 443}:
        raise ValueError("Use HTTPS on a supported cover host or upload the image.")
    return u


class LimitedError(Exception):
    pass


async def fetch(client: httpx.AsyncClient, url: str, limit: int = LIMIT) -> bytes:
    for _ in range(4):
        u = allowed(url)
        if time.monotonic() < _cooldown.get(u.host, 0):
            raise LimitedError()
        wait = _last_request.get(u.host, 0) + 1 - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        _last_request[u.host] = time.monotonic()
        async with client.stream("GET", u) as response:
            if response.status_code == 429:
                delay = response.headers.get("retry-after", "")
                _cooldown[u.host] = time.monotonic() + max(
                    60, min(int(delay) if delay.isdecimal() else 900, 86400)
                )
                raise LimitedError()
            if response.is_redirect:
                url = str(u.join(response.headers["location"]))
                continue
            if response.status_code == 404:
                return b""
            response.raise_for_status()
            buf = bytearray()
            async for block in response.aiter_bytes(65536):
                buf.extend(block)
                if len(buf) > limit:
                    raise ValueError("Cover response too large")
            return bytes(buf)
    raise ValueError("Too many redirects")


def candidate(
    root: Path, data: bytes, provider: str, proof: str = "Manual review required"
) -> Record:
    if not 0 < len(data) <= LIMIT:
        raise ValueError("Choose a cover up to 20 MiB.")
    with Image.open(io.BytesIO(data)) as image:
        w, h = image.size
        ext = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp"}.get(image.format or "")
        if not ext or w * h > 30000000 or getattr(image, "is_animated", False) or min(w, h) < 50:
            raise ValueError("Use a still JPEG, PNG or WebP up to 30 megapixels.")
        image.load()
        gray = image.convert("L")
        if gray.getextrema()[0] == gray.getextrema()[1]:
            raise ValueError("Blank cover")
        quant = getattr(image, "quantization", {})
        poor_compression = bool(quant.get(0) and sum(quant[0]) / len(quant[0]) > 70)
        if w < 800 or h < 1200:
            proof = "Low resolution"
        elif (
            ImageStat.Stat(gray.filter(ImageFilter.FIND_EDGES).crop((2, 2, w - 2, h - 2))).stddev[0]
            < 6
            or poor_compression
            or "watermark" in str(image.info.get("comment", "")).lower()
        ):
            proof = "Manual review required"
        quality = (
            "Preferred"
            if w >= 1600 and h >= 2400
            else "Recommended"
            if w >= 1200 and h >= 1800
            else "Standard"
        )
        image.thumbnail((240, 360))
        thumb = io.BytesIO()
        image.convert("RGB").save(thumb, "JPEG", quality=88)
    return dict(
        file=store(root, data, ext),
        thumb=store(root, thumb.getvalue(), ".jpg"),
        provider=provider,
        dimensions=f"{w} x {h}",
        quality=quality,
        status=proof,
    )


def preview(old: Record, result: Record) -> Record:
    # Never remove approved artwork while its replacement awaits consent.
    if old.get("status") in VERIFIED:
        result["previous"] = {
            k: v for k, v in old.items() if k not in {"previous", "url", "queued"}
        }
    elif old.get("previous"):
        result["previous"] = old["previous"]
    return result


def norm(text: str) -> str:
    return " ".join(re.findall(r"\w+", text.casefold()))


def edition_titles(series: str, book: Record) -> set[str]:
    if book["volume"] is None:
        return {norm(book["title"])}
    return {norm(f"{series} {label} {book['volume']} {book['title']}") for label in ("vol", "volume")}


def proof(
    series: str,
    b: Record,
    title: str,
    publisher: str,
    year: str,
    language: str,
    isbn: str,
    binding: str,
) -> str:
    """An ISBN hit alone is insufficient. Require explicit paperback evidence."""
    text = norm(title)
    match = re.search(r"\b(?:vol|volume) 0*(\d+)\b", text)
    if (isbn and isbn != b["isbn"]) or (
        match and int(match[1]) != b["volume"]
        and not (b["volume"] is None and text == norm(b["title"]))
    ):
        return "Wrong edition"
    if b["edition"] != "paperback":
        return "Manual review required"
    if re.search(
        r"\b(hardback|hardcover|deluxe|omnibus|compendium|variant|reprint|box set|collector)\b",
        norm(title + " " + binding),
    ):
        return "Wrong edition"
    if language == "eng":
        language = "en"
    if any(
        x and y and norm(x) != norm(y)
        for x, y in [
            (publisher, b["publisher"]),
            (language, b["language"]),
            (year, (b["published"] or "")[:4]),
        ]
    ):
        return "Wrong edition"
    if (
        (match or b["volume"] is None)
        and isbn
        and year
        and b["published"]
        and publisher
        and b["publisher"]
        and language
        and norm(binding) in {"paperback", "trade paperback", "tpb", "softcover"}
        and text in edition_titles(series, b)
    ):
        return "Official cover verified"
    return "Manual review required"


async def isbn_source(
    client: httpx.AsyncClient, series: str, b: Record, google: bool
) -> AsyncIterator[tuple[str, str]]:
    code = b["isbn"]
    url = (
        f"https://www.googleapis.com/books/v1/volumes?q=isbn:{code}"
        if google
        else f"https://openlibrary.org/isbn/{code}.json"
    )
    obj = json.loads(await fetch(client, url, 2**21) or b"{}")
    if google:
        for item in obj.get("items", []):
            v = item["volumeInfo"]
            if code not in [i["identifier"] for i in v.get("industryIdentifiers", [])]:
                continue
            links = v.get("imageLinks", {})
            link = next(
                (links[k] for k in ("extraLarge", "large", "medium", "thumbnail") if links.get(k)),
                None,
            )
            if link:
                yield (
                    link.replace("http://", "https://"),
                    proof(
                        series,
                        b,
                        v["title"] + " " + v.get("subtitle", ""),
                        v.get("publisher", ""),
                        v.get("publishedDate", "")[:4],
                        v.get("language", ""),
                        code,
                        "",
                    ),
                )
    elif code in obj.get("isbn_13", []):
        year = re.search(r"\b\d{4}\b", obj.get("publish_date", ""))
        lang = (obj.get("languages") or [{}])[0].get("key", "").split("/")[-1]
        yield (
            f"https://covers.openlibrary.org/b/isbn/{code}-L.jpg?default=false",
            proof(
                series,
                b,
                obj["title"] + " " + obj.get("subtitle", ""),
                (obj.get("publishers") or [""])[0],
                year[0] if year else "",
                lang,
                code,
                obj.get("physical_format", ""),
            ),
        )


def existing(root: Path, path: Path) -> Record:
    stamp(path)
    reader = ArchiveReader(path)
    return candidate(
        root, reader.read_file(pages(reader)[0], max_bytes=LIMIT), "Existing collection"
    )


def same_art(root: Path, left: str, right: str) -> bool:
    """Require an edition-verified reference first. Reject even modest visual differences."""
    samples = []
    for candidate_file in (left, right):
        with Image.open(root / candidate_file) as im:
            samples.append(ImageOps.exif_transpose(im).convert("RGB").resize((72, 108)))
    diff = ImageChops.difference(*samples)
    return (
        max(ImageStat.Stat(diff).rms) < 5 and max(hi for _, hi in ImageStat.Stat(diff).extrema) < 45
    )


async def discover(
    factory: async_sessionmaker[AsyncSession], root: Path, series: str, b: Record, url: str = ""
) -> Record:
    results: list[Record] = []
    failures = []
    cv = b["collection_cv"]
    async with httpx.AsyncClient(
        timeout=10,
        headers={"User-Agent": "Pullbox/1.3 TPB cover review", "Accept-Encoding": "identity"},
        trust_env=False,
    ) as client:

        async def lookup(provider: str, link: str, verdict: str = "Manual review required") -> None:
            if verdict == "Wrong edition":
                failures.append(verdict)
                return
            data = await fetch(client, link)
            if data:
                results.append(await asyncio.to_thread(candidate, root, data, provider, verdict))

        async def search(source: str) -> None:
            if source == "URL":
                await lookup(source, url)
            elif source == "PRH":
                # Distributor artwork is evidence for review, never proof of binding.
                link = "https://images.penguinrandomhouse.com/cover/m/" + b["isbn"] + "?alt=none"
                await lookup(source, link)
            elif source == "Publisher":
                await lookup(source, b["publisher_cover"])
            elif source == "Comic Vine":
                async with factory() as db:
                    local = (
                        await db.execute(
                            select(Issue, LibraryFile.file_path, LibraryRoot.path)
                            .outerjoin(LibraryFile, LibraryFile.issue_id == Issue.id)
                            .outerjoin(LibraryRoot, LibraryFile.library_root_id == LibraryRoot.id)
                            .where(Issue.comicvine_id == cv)
                        )
                    ).first()
                    if local:
                        issue, path, base = local
                        if issue.issue_type not in {IssueType.TPB, IssueType.VOLUME}:
                            failures.append("Wrong edition")
                            return
                        if path and Path(path).is_relative_to(base):
                            results.append(await asyncio.to_thread(existing, root, Path(path)))
                        link = issue.cover_url
                    else:
                        key = await get_comicvine_api_key(db)
                        if not key:
                            return
                        provider = build_persistent_import_metadata_provider(
                            db, ComicVineProvider(api_key=key)
                        )
                        entry = await provider.get_issue(str(cv))
                        link = entry.cover_url
                if link:
                    await lookup(source, link)
            else:
                async for link, verdict in isbn_source(client, series, b, source == "Google Books"):
                    await lookup(source, link, verdict)

        sources = (
            ["URL"]
            if url
            else (["Comic Vine"] if cv else [])
            + (["Publisher"] if b["publisher_cover"] else [])
            + (["Open Library"] if b["isbn"] else [])
            + (["PRH"] if b["isbn"] and norm(b["publisher"]) in DISTRIBUTED else [])
            + (["Google Books"] if b["isbn"] else [])
        )
        for source in sources:
            try:
                await asyncio.wait_for(search(source), timeout=25)
            except LimitedError:
                failures.append("Rate limited")
            except ComicVineError as exc:
                failures.append(
                    "Rate limited" if exc.status_code == 429 else "Provider unavailable"
                )
            except (
                httpx.HTTPError,
                ValueError,
                OSError,
                TimeoutError,
                KeyError,
                TypeError,
                Image.DecompressionBombError,
                httpx.InvalidURL,
                AttributeError,
            ):
                failures.append("Provider unavailable")
            if any(c["status"] == "Official cover verified" and c["quality"] == "Preferred"
                   for c in results):
                break
            # Keep the established explicit-ISBN behavior, unless this is a
            # discovery-assisted search explicitly requesting higher resolution.
            if not b.get("prefer_hd") and any(c["status"] == "Official cover verified" for c in results):
                break
    if not results:
        return {
            "status": next(
                (
                    s
                    for s in ("Rate limited", "Provider unavailable", "Wrong edition")
                    if s in failures
                ),
                "Cover missing",
            )
        }
    results.sort(
        key=lambda c: (
            c["status"] == "Official cover verified",
            c["status"] != "Low resolution",
            {"Preferred": 3, "Recommended": 2, "Standard": 1}[c["quality"]],
            c["provider"] == "Existing collection",
        ),
        reverse=True,
    )
    best = results[0]
    if best["status"] == "Official cover verified":
        for item in results:
            if (
                item["provider"] == "Existing collection"
                and item["status"] != "Low resolution"
                and (not b.get("prefer_hd") or item["quality"] == best["quality"])
                and (
                    item["file"] == best["file"]
                    or await asyncio.to_thread(same_art, root, item["file"], best["file"])
                )
            ):
                return {**item, "status": "Existing cover verified"}
    return best
