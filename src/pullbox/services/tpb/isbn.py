"""Conservative physical-edition ISBN discovery for TPB artwork.

Search results are work-level hints only. Each accepted ISBN is validated
against an individual edition record. Never guess a format or an ISBN.
"""
import asyncio
import json
import re
from urllib.parse import urlencode

import httpx

from . import covers
from .maps import Book, Record

BINDINGS = {"paperback", "trade paperback", "tpb", "softcover"}


def edition_match(series: str, book: Record, record: Record) -> bool:
    if book["edition"] != "paperback":
        return False
    title = covers.norm((record.get("title") or "") + " " + (record.get("subtitle") or ""))
    # Accept explicit volume + collection title, not a work-level title alone.
    expected = {
        covers.norm(f"{series} {label} {book['volume']} {book['title']}")
        for label in ("vol", "volume")
    }
    if title not in expected:
        return False
    if covers.norm(record.get("physical_format") or "") not in BINDINGS:
        return False
    languages = {
        entry.get("key", "").rsplit("/", 1)[-1]
        for entry in record.get("languages", []) if isinstance(entry, dict)
    }
    lang = "eng" if book["language"] == "en" else book["language"]
    if not languages or not languages <= {lang, book["language"]}:
        return False
    publishers = [covers.norm(p) for p in record.get("publishers", []) if isinstance(p, str)]
    if not publishers or (book["publisher"] and covers.norm(book["publisher"]) not in publishers):
        return False
    year = re.search(r"\b\d{4}\b", record.get("publish_date") or "")
    if book["published"] and (not year or year[0] != str(book["published"])[:4]):
        return False
    return True


def codes(record: Record) -> set[str]:
    result = set()
    for value in [*record.get("isbn_13", []), *record.get("isbn_10", [])]:
        try:
            code = Book.isbn_checksum(value)
        except (ValueError, TypeError, AttributeError):
            continue
        if code:
            result.add(code)
    return result


async def discover(series: str, book: Record) -> Record:
    if book["isbn"]:
        return {"isbn": book["isbn"], "status": "ISBN supplied"}
    if book["edition"] != "paperback":
        return {"status": "ISBN edition requires manual review"}
    found: dict[str, Record] = {}
    failures = []
    async with httpx.AsyncClient(timeout=10, trust_env=False,
                                 headers={"User-Agent": "Pullbox/1.3 TPB ISBN discovery"}) as client:
        async def read(url):
            return json.loads(await covers.fetch(client, url, 2**21) or b"{}")

        def accept(record, provider):
            if edition_match(series, book, record):
                for code in codes(record):
                    found[code] = {"isbn": code, "status": "ISBN verified", "provider": provider}

        query = f"{series} Vol {book['volume']} {book['title']}"
        try:
            obj = await read("https://openlibrary.org/search.json?" + urlencode(
                {"title": query, "fields": "edition_key", "limit": 5}))
            keys = list(dict.fromkeys(
                key for doc in obj.get("docs", []) for key in doc.get("edition_key", [])
                if isinstance(key, str) and re.fullmatch(r"OL[0-9]+M", key)
            ))[:8]
            for key in keys:
                try:
                    accept(await read(f"https://openlibrary.org/books/{key}.json"), "Open Library")
                except (ValueError, TypeError, KeyError, httpx.HTTPError):
                    failures.append("ISBN provider unavailable")
        except covers.LimitedError:
            failures.append("ISBN rate limited")
        except (ValueError, TypeError, KeyError, httpx.HTTPError):
            failures.append("ISBN provider unavailable")
        # Google identifies candidates, but its volumeInfo usually lacks binding.
        # Require independent edition evidence before accepting those candidates.
        if not found:
            try:
                obj = await read("https://www.googleapis.com/books/v1/volumes?" + urlencode(
                    {"q": f"intitle:{query}", "maxResults": 5}))
                candidates = set()
                for item in obj.get("items", []):
                    v = item.get("volumeInfo", {})
                    candidates.update(codes({
                        "isbn_13": [x.get("identifier") for x in v.get("industryIdentifiers", [])
                                    if x.get("type") == "ISBN_13"],
                        "isbn_10": [x.get("identifier") for x in v.get("industryIdentifiers", [])
                                    if x.get("type") == "ISBN_10"],
                    }))
                for code in sorted(candidates)[:5]:
                    record = await read(f"https://openlibrary.org/isbn/{code}.json")
                    if code in codes(record):
                        accept(record, "Google Books + Open Library")
            except covers.LimitedError:
                failures.append("ISBN rate limited")
            except (ValueError, TypeError, KeyError, httpx.HTTPError):
                failures.append("ISBN provider unavailable")
    if len(found) == 1:
        return next(iter(found.values()))
    if len(found) > 1:
        return {"status": "Multiple matching ISBNs; manual review required"}
    return {"status": failures[0] if failures else "ISBN not found"}
