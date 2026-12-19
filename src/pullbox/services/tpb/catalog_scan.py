"""Resumable catalogue work list. Only parsed facts cross a checkpoint."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from dataclasses import asdict, replace
from datetime import date, datetime
from urllib.parse import parse_qs, quote, urlencode, urlsplit

import httpx

from . import discovery_sources as src
from .series_identity import split_title

REQUESTS_PER_SLICE = 28
SLICE_SECONDS = 45
CONCURRENCY = 3
MIRRORS = ("prhcomics.com", "www.penguinrandomhouseretail.com", "prhinternationalsales.com")


def pack(p: src.Product) -> dict:
    return {**asdict(p), "published": p.published.isoformat()}


def unpack(row: dict) -> src.Product:
    segments = tuple(src.Segment(s["series"], tuple(s["numbers"])) for s in row["segments"])
    return src.Product(
        **{**row, "published": date.fromisoformat(row["published"]), "segments": segments}
    )


def read_index(page, product, series, year, url):
    """An ISBN-matched printed index supplies a reviewable statement, never a guess."""
    if product.isbn not in src.isbn_codes(page.text) or not year:
        return None
    if not re.search(r"\bISBN\s*:?\s*" + r"[\s\-–]*".join(product.isbn) + r"\b", page.text, re.I):
        return None
    if src.norm(product.title) not in src.norm(page.text):
        return None
    if product.volume is not None and not re.search(
        rf"\bVolume\s*:?\s*0*{product.volume}\b", page.text, re.I
    ):
        return None
    lines = src.collected_lines(page.parts)
    if len(lines) != 1:
        return None
    publisher = src.norm(product.publisher).removesuffix(" comics")
    line = re.sub(
        r"\(([^(),]+),\s*((?:19|20)\d\d) series\)",
        lambda m: f"({m[2]})" if src.publisher_match(m[1], publisher) else m[0],
        lines[0],
        flags=re.I,
    )
    segments = src.contents_for_edition(series, line, product.volume)
    if not any(
        src.primary_segment(series, s.series) and split_title(s.series).year == year
        for s in segments
    ):
        return None
    return replace(
        product,
        official=False,
        printed_index=True,
        run_confirmed=True,
        content=lines[0],
        segments=segments,
        source=url,
    )


def statement(product, series, year):
    def identity(name):
        t = split_title(name)
        return (t.base, t.year or (year if src.primary_segment(series, name) else None))

    return tuple((identity(s.series), n) for s in product.segments for n in s.numbers)


def combine(products, series, year):
    """Cross-check whole statements at ISBN level without stitching lists."""
    editions = {}
    for p in products:
        editions.setdefault(p.isbn, []).append(p)
    result = []
    for _, group in sorted(editions.items()):
        official = src.prefer_complete([p for p in group if p.official])
        indexes = [p for p in group if p.printed_index]
        secondary = [p for p in group if not p.printed_index and not p.official]
        if not official:
            result.extend(indexes or secondary)
            continue
        different = [
            p
            for p in indexes
            if any(statement(p, series, year) != statement(o, series, year) for o in official)
        ]
        if different:
            # Preserve both statements in the evidence. Never silently replace
            # published boundaries with a solicitation or a community index.
            result.extend(
                replace(
                    p,
                    source=f"{p.source}; distributor: {official[0].source} "
                    f"({official[0].content[:200]})",
                )
                for p in different
            )
        elif not any(p.content for p in official) and secondary:
            result.extend(secondary)
        else:
            seen = set()
            for p in sorted(official, key=lambda o: (not o.run_confirmed, not o.author, o.source)):
                key = (
                    src.edition_key(p),
                    statement(p, series, year),
                    p.content if not p.segments else "",
                )
                if key not in seen:
                    result.append(p)
                    seen.add(key)
    return result


def open_edition(text, series, publisher, code, url):
    """Bibliographic edition with explicit contents is always review-only."""
    from .isbn import codes

    obj = json.loads(text)
    if code not in codes(obj) or src.norm(obj.get("physical_format", "")) not in {
        "paperback",
        "trade paperback",
        "softcover",
    }:
        return None
    if not any(src.publisher_match(pub, publisher) for pub in obj.get("publishers", [])):
        return None
    languages = {lang.get("key", "").split("/")[-1] for lang in obj.get("languages", [])}
    if languages not in ({"eng"}, {"en"}):
        return None
    title = obj.get("title", "")
    if obj.get("subtitle"):
        title += ": " + obj["subtitle"]
    parsed = src.trade_title(series, title, event=True)
    if not parsed:
        return None
    description = obj.get("description", "")
    if isinstance(description, dict):
        description = description.get("value", "")
    lines = src.collected_lines(src.Page(description).parts)
    if len(lines) != 1 or not (segments := src.contents_for_edition(series, lines[0], parsed[0])):
        return None
    for fmt in ("%B %d, %Y", "%b %d, %Y", "%Y-%m-%d", "%d %B %Y"):
        try:
            published = datetime.strptime(obj["publish_date"], fmt).date()
            return src.Product(
                *parsed, code, publisher, published, lines[0], segments, url, official=False
            )
        except ValueError:
            continue
    return None


def page_numbers(page, current):
    """Only consume pagination numbers. Never follow arbitrary catalogue URLs."""
    for href, label in page.links:
        parts = urlsplit(href)
        if parts.netloc and parts.hostname != "prhcomics.com":
            continue
        value = parse_qs(parts.query).get("paged", [""])[0]
        path = re.fullmatch(r"/page/(\d+)/?", parts.path)
        value = path[1] if path else value
        if (
            value.isdigit()
            and int(value) > current
            and (label.isdigit() or label.lower().startswith("next") or int(value) == current + 1)
        ):
            yield int(value)


class Scan:
    def __init__(self, series, publisher, year, known, writers, cursor, local, cache):
        self.series, self.publisher, self.year = series, publisher, year
        self.writers = writers
        self.data = cursor or {
            "pending": [],
            "done": [],
            "products": [],
            "hints": {},
            "notices": [],
            "requests": 0,
            "identified": False,
            "success": False,
            "missed": [],
            "retry": {},
            "pages": {},
            "not_before": {},
            "reuse": [],
            "denied": [],
            "started": time.time(),
        }
        self.pending = self.data["pending"]
        self.done = set(self.data["done"])
        self.cache = cache or {}
        self.products = [unpack(p) for p in self.data["products"]]
        self.queued = {self.key(job[1], job[2]): job for job in self.pending}
        if cursor:
            return
        if self.cache.get("expires", 0) > time.time():
            # Reuse only verified facts for the same series identity, never
            # negative results. Keep the original expiration across rescans.
            for row in self.cache.get("products", []):
                code = row["isbn"]
                if code not in self.cache.get("positive", ()):
                    continue
                self.products.append(unpack(row))
                self.done.add(self.key("product", code))
                self.data["reuse"].append(code)
                self.data["hints"][code] = list(self.cache["hints"][code])
                self.data["success"] = True
            for code, origins in self.cache.get("hints", {}).items():
                if "Related format" in origins or "Related edition" in origins:
                    self.hint(code, "Related edition", 6)
        for code in known:
            self.hint(code, "Previous ISBN", 2)
        for record in local or ():
            self.hint(record["isbn"], record["source"], 2)
        for title in [f"{series} ({year} comic book)", series] if year else [series]:
            self.add("wiki", title)
        self.add("home", "")
        self.add("open", 1)
        self.add("google", 0)
        if writers:
            self.add("open-writer", 1)

    @staticmethod
    def key(kind, arg):
        return f"{kind}:{arg}"

    def add(self, kind, arg, priority=1):
        key = self.key(kind, arg)
        if key in self.done:
            return
        if key in self.queued:
            self.queued[key][0] = min(priority, self.queued[key][0])
            return
        job = [priority, kind, arg]
        self.pending.append(job)
        self.queued[key] = job

    def hint(self, code, origin, priority):
        if code not in src.isbn_codes(code):
            return
        found = self.data["hints"].setdefault(code, [])
        if origin not in found:
            found.append(origin)
        self.add("product", code, priority)

    def url(self, kind, arg):
        if kind == "wiki":
            return "https://en.wikipedia.org/w/api.php?" + urlencode(
                {
                    "action": "parse",
                    "page": arg,
                    "prop": "text",
                    "redirects": 1,
                    "format": "json",
                    "formatversion": 2,
                }
            )
        if kind == "article":
            return "https://en.wikipedia.org/wiki/" + quote(arg.replace(" ", "_"), safe="")
        if kind == "home":
            return "https://prhcomics.com/"
        if kind.startswith("listing"):
            query = self.series + (" " + self.writers[0] if kind == "listing-writer" else "")
            params = {"s": query}
            if nonce := self.data.get("nonce"):
                params["_wpnonce-search"] = nonce
            path = f"page/{arg}/" if arg > 1 else ""
            return f"https://prhcomics.com/{path}?" + urlencode(params)
        if kind == "edition":
            return f"https://openlibrary.org/isbn/{arg}.json"
        if kind.startswith("open"):
            return "https://openlibrary.org/search.json?" + urlencode(
                {
                    "title": self.series,
                    "fields": "key,title,isbn,first_publish_year",
                    "limit": 50,
                    "lang": "en",
                    "page": arg,
                    **({"author": self.writers[0]} if kind == "open-writer" else {}),
                }
            )
        if kind == "google":
            return "https://www.googleapis.com/books/v1/volumes?" + urlencode(
                {
                    "q": f'intitle:"{self.series}"',
                    "langRestrict": "en",
                    "printType": "books",
                    "maxResults": 40,
                    "startIndex": arg,
                    "fields": "totalItems,items(id,volumeInfo(title,subtitle,publisher,publishedDate,language,industryIdentifiers))",
                }
            )
        if kind == "product":
            return f"https://{MIRRORS[0]}/book/?isbn={arg}"
        if kind.startswith("mirror"):
            return f"https://{MIRRORS[int(kind[-1])]}/book/?isbn={arg}"
        if kind == "gcd":
            return f"https://www.comics.org/isbn/{arg}/"
        if kind == "index":
            return f"https://www.comics.org/issue/{arg.split('/')[-1]}/"
        if kind == "dc":
            return src.dc_product_url(self.series, self.year, self.by_isbn(arg))
        raise ValueError("Invalid discovery job")

    def by_isbn(self, code):
        return next(p for p in self.products if p.isbn == code and p.official)

    def wiki(self, kind, arg, text):
        if kind == "wiki":
            obj = json.loads(text)
            if not obj.get("parse"):
                self.add("article", arg)
                return
        else:
            page = src.Page(text)
            obj = {"parse": {"title": next(iter(page.headings), ""), "text": text}}
        codes, tied = src.wiki_hints(obj, self.series, self.year)
        self.data["identified"] |= tied
        for code in codes:
            self.hint(code, "Wikipedia", 4 if tied else 8)
        for p in src.wiki_products(obj, self.series, self.publisher, self.year):
            self.products.append(p)
            self.hint(p.isbn, p.source, 3)
            self.hint(p.isbn, "Run table", 3)
        self.data["success"] |= bool(codes or tied)

    def bibliography(self, kind, arg, text):
        obj = json.loads(text)
        google = kind == "google"
        if "error" in obj:
            raise ValueError("Provider returned an error")
        docs = obj.get("items" if google else "docs", [])
        # Providers sometimes repeat the last records with a fresh offset or request ID.
        self.check_page(kind, json.dumps(docs, sort_keys=True))
        total = obj.get("totalItems" if google else "numFound", obj.get("num_found"))
        self.data["success"] |= bool(docs)
        for doc in docs:
            if google:
                item = doc.get("volumeInfo", {})
                if item.get("language", "en") != "en":
                    continue
                if item.get("publisher") and not src.publisher_match(
                    item["publisher"], self.publisher
                ):
                    continue
                codes = [
                    i["identifier"]
                    for i in item.get("industryIdentifiers", [])
                    if i.get("type") == "ISBN_13" and i.get("identifier")
                ]
                title = " ".join([item.get("title", ""), item.get("subtitle", "")])
                first = str(item.get("publishedDate", ""))[:4]
            else:
                title = doc.get("title", "")
                first = str(doc.get("first_publish_year", ""))
                codes = doc.get("isbn", [])
            if first.isdigit() and self.year and int(first) < self.year:
                continue
            # Work-level records can mix bindings and dates. Use only as seeds.
            if src.trade_title(self.series, title) or src.primary_segment(self.series, title):
                for code in src.isbn_codes(" ".join(str(c) for c in codes)):
                    self.hint(code, "Google Books" if google else "Open Library", 5)
        consumed = arg + len(docs) if google else (arg - 1) * 50 + len(docs)
        if (isinstance(total, int) and consumed < total) or (
            total is None and len(docs) == (40 if google else 50)
        ):
            if not docs:
                raise ValueError("Pagination stopped before the advertised total")
            self.add(kind, consumed if google else arg + 1, 6)
            if not google and len(docs) < 50:
                # Page numbers advance by the requested page size, even if a
                # provider truncated this page. Keep searching but report the gap.
                raise ValueError("Short page before the advertised total")

    def check_page(self, kind, payload):
        signature = hashlib.sha256(payload.encode()).hexdigest()
        pages = self.data["pages"].setdefault(kind, [])
        if signature in pages:
            raise ValueError("Repeated page; pagination incomplete")
        pages.append(signature)

    def process(self, kind, arg, url, text):
        if kind in ("wiki", "article"):
            self.wiki(kind, arg, text)
        elif kind.startswith("open") or kind == "google":
            self.bibliography(kind, arg, text)
        elif kind == "edition":
            p = open_edition(text, self.series, self.publisher, arg, url)
            if p:
                self.data["success"] = True
                self.products.append(p)
        elif kind == "home":
            self.data["nonce"] = src.Page(text).search_nonce
            if self.writers:
                self.add("listing-writer", 1)
            self.add("listing", 1)
        elif kind.startswith("listing"):
            self.check_page(kind, text)
            page = src.Page(text)
            for code in src.related_isbns(page, self.series):
                self.hint(code, "PRH title search", 2 if kind == "listing-writer" else 4)
            # A series search can return an event with a completely unrelated
            # title. Follow those leads last, never crawl its recommendations.
            for code in src.related_isbns(page, self.series, listing=True):
                self.hint(code, "PRH catalogue search", 7)
            if any(page_numbers(page, arg)):
                self.add(kind, arg + 1, 4)
        elif kind == "product" or kind.startswith("mirror"):
            page = src.Page(text)
            p = src.parse_product(page, self.series, self.publisher, arg, url)
            heading = next(
                (h for h in page.headings if src.trade_title(self.series, h, event=True)), None
            )
            if heading:
                siblings = src.related_isbns(page, self.series, heading)
                for code in siblings:
                    self.hint(code, "Related format", 2)
                if p or src.title_hint(self.series, heading):
                    for code in src.related_isbns(page, self.series):
                        self.hint(code, "Related edition", 6)
                if not p and siblings and "hardcover" in src.norm(page.text):
                    return
            if p and (not self.year or p.published.year >= self.year):
                self.data["success"] = True
                self.products.append(p)
                self.add("gcd", arg, 5)
                if (not p.content or p.volume is None) and src.dc_product_url(
                    self.series, self.year, p
                ):
                    self.add("dc", arg, 4)
            self.more_formats(kind, arg)
        elif kind == "dc":
            p = src.parse_dc_contents(
                src.Page(text), self.series, self.year, self.by_isbn(arg), url
            )
            if p:
                self.products.append(p)
                self.add("gcd", arg, 5)
        elif kind in {"index", "gcd"}:
            page = src.Page(text)
            code = arg.split("/")[0]
            p = read_index(page, self.by_isbn(code), self.series, self.year, url)
            if p:
                self.products.append(p)
            elif kind == "gcd":
                # ISBN results can redirect to a single record, or return a table.
                for href, label in page.links:
                    if (link := re.fullmatch(r"/issue/(\d+)/?", urlsplit(href).path)) and (
                        src.norm(self.series) in src.norm(label) or label.lstrip("#").isdigit()
                    ):
                        self.add("index", f"{code}/{link[1]}", 5)

    def more_formats(self, kind, arg):
        if kind == "product":
            self.add("mirror1", arg, 3)
        elif kind == "mirror2" and not any(p.isbn == arg and p.segments for p in self.products):
            self.add("edition", arg, 6)
        if kind == "mirror1" and not any(
            p.official and p.isbn == arg and p.segments for p in self.products
        ):
            self.add("mirror2", arg, 4)

    def fail(self, job, url, exc):
        priority, kind, arg = job
        key = self.key(kind, arg)
        host = urlsplit(url).hostname
        status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
        if kind == "wiki":
            self.add("article", arg)
        elif kind == "home":
            if self.writers:
                self.add("listing-writer", 1)
            self.add("listing", 1)
        self.more_formats(kind, arg)
        # A missing product is a valid negative lookup. A missing *page*
        # advertised by a catalogue means that the sweep is incomplete.
        if status == 404 and not (kind.startswith(("listing", "open")) or kind == "google"):
            return
        reason = (
            f"HTTP {status}"
            if status
            else str(exc)[:100]
            if isinstance(exc, ValueError)
            else type(exc).__name__
        )
        message = f"{host}: {reason}"
        if message not in self.data["notices"]:
            self.data["notices"].append(message)
        # Transient failures retry once per sweep. A host embargo survives
        # service restart, and never stalls work on the other providers.
        remaining = src._cooldown.get(host, 0) - time.monotonic()
        if status == 403 or host in self.data["denied"]:
            if host not in self.data["denied"]:
                self.data["denied"].append(host)
            self.data["missed"].append(key)
            return
        if remaining > 0 or status == 429:
            self.data["not_before"][host] = time.time() + max(remaining, 60)
        if not self.data["retry"].get(key) and (
            status == 429
            or remaining > 0
            or (status and status >= 500)
            or isinstance(exc, httpx.TransportError)
            or "timed out" in reason
        ):
            self.data["retry"][key] = time.time() + max(15, remaining)
            self.done.discard(key)
            self.add(kind, arg, priority + 1)
            return
        self.data["missed"].append(key)

    def snapshot(self):
        return {
            **self.data,
            "done": sorted(self.done),
            "products": [pack(p) for p in self.products],
        }

    def progress(self):
        return {
            "requests": self.data["requests"],
            "pending": len(self.pending),
            "isbns": len(self.data["hints"]),
            "checked": sum(k.startswith("product:") for k in self.done),
            "editions": len({p.isbn for p in self.products if p.official}),
            "failed": len(self.data["missed"]),
            "cached": len(set(self.data["reuse"])),
        }

    def next_batch(self, budget, products):
        group, hosts = [], set()
        now = time.time()
        for job in sorted(self.pending, key=lambda j: j[0]):
            _, kind, arg = job
            host = urlsplit(self.url(kind, arg)).hostname
            if host in hosts or self.data["not_before"].get(host, 0) > now:
                continue
            if self.data["retry"].get(self.key(kind, arg), 0) > now:
                continue
            if kind == "product" and not products:
                continue
            group.append(job)
            hosts.add(host)
            if len(group) == min(CONCURRENCY, budget):
                break
        return group

    async def run(self, checkpoint):
        budget = REQUESTS_PER_SLICE
        product_limit = src.MAX_PRODUCTS
        deadline = time.monotonic() + SLICE_SECONDS
        async with httpx.AsyncClient(
            timeout=7,
            trust_env=False,
            follow_redirects=False,
            headers={
                "User-Agent": "Pullbox/1.3 TPB catalog discovery (self-hosted comics library)"
            },
        ) as client:
            while self.pending and budget and time.monotonic() < deadline:
                jobs = self.next_batch(budget, product_limit)
                if not jobs:
                    if product_limit:
                        self.data["resume_at"] = min(
                            max(
                                self.data["not_before"].get(urlsplit(self.url(k, a)).hostname, 0),
                                self.data["retry"].get(self.key(k, a), 0),
                            )
                            for _, k, a in self.pending
                        )
                    break
                urls = [self.url(kind, arg) for _, kind, arg in jobs]

                async def fetch(url):
                    host = urlsplit(url).hostname
                    if host in self.data["denied"]:
                        raise ValueError("Access denied")
                    return await src.read(client, url)

                answers = await asyncio.gather(
                    *(fetch(url) for url in urls), return_exceptions=True
                )
                for job, url, answer in zip(jobs, urls, answers, strict=True):
                    _, kind, arg = job
                    key = self.key(kind, arg)
                    self.pending.remove(job)
                    self.queued.pop(key, None)
                    self.done.add(key)
                    self.data["requests"] += 1
                    budget -= 1
                    product_limit -= int(kind == "product")
                    try:
                        if isinstance(answer, BaseException):
                            raise answer
                        # Parsing a large HTML table must not monopolize the web event loop.
                        await asyncio.to_thread(self.process, kind, arg, url, answer)
                    except (
                        httpx.HTTPError,
                        ValueError,
                        TypeError,
                        KeyError,
                        AttributeError,
                        OverflowError,
                    ) as exc:
                        self.fail(job, url, exc)
                if checkpoint and self.pending:
                    await checkpoint(self.snapshot(), self.progress())
        products = combine(self.products, self.series, self.year)
        notices = list(self.data["notices"])
        if any(not p.official and not p.printed_index for p in products):
            notices.append(
                "Secondary catalog used as review-only fallback; confirm before assembly"
            )
        if not self.data["hints"]:
            notices.append("No matching ISBNs found in public bibliographic sources")
        elif not products:
            notices.append(
                f"No matching publisher paperback found among {self.progress()['checked']} ISBN(s) checked"
            )
        if self.pending:
            notices.append("Catalog search limit reached; continuation scheduled")
        positive = {p.isbn for p in products if p.official and p.segments}
        for k in self.data["missed"]:
            positive.discard(k.split(":")[-1].split("/")[0])
        return src.SearchResult(
            products,
            self.data["identified"],
            notices,
            self.data["success"],
            self.writers,
            self.snapshot() if self.pending else None,
            self.progress(),
            {
                "hints": self.data["hints"],
                "products": [pack(p) for p in self.products],
                "positive": sorted(positive),
                "expires": self.cache.get("expires", 0)
                if self.data["reuse"]
                else self.data["started"] + 6 * 3600,
            },
            bool(self.pending or self.data["missed"]),
        )


async def scan(series, publisher, year, known, writers, *, continuation, local, cache, checkpoint):
    return await Scan(series, publisher, year, known, writers, continuation, local, cache).run(
        checkpoint
    )


async def lookup_isbn(series: str, publisher: str, year: int | None, code: str):
    """Look up one explicit ISBN, without expanding to related books or search pages."""
    if code not in src.isbn_codes(code):
        raise ValueError("Invalid ISBN")
    diagnostics = []
    async with httpx.AsyncClient(
        timeout=7, trust_env=False, follow_redirects=False,
        headers={"User-Agent": "Pullbox/1.3 TPB ISBN lookup"},
    ) as client:
        async def fetch(url):
            try:
                return await src.read(client, url)
            except (ValueError, httpx.HTTPError) as exc:
                diagnostics.append(f"{urlsplit(url).hostname}: {str(exc)[:120]}")
                return ""

        urls = [f"https://{host}/book/?isbn={code}" for host in MIRRORS]
        open_url = f"https://openlibrary.org/isbn/{code}.json"
        pages = await asyncio.gather(*(fetch(url) for url in [*urls, open_url]))
        products = [
            p for url, page in zip(urls, pages[:len(urls)], strict=True)
            if (p := src.parse_product(src.Page(page), series, publisher, code, url))
        ]
        if pages[-1]:
            try:
                edition = open_edition(pages[-1], series, publisher, code, open_url)
                if edition:
                    products.append(edition)
            except (ValueError, TypeError, KeyError, AttributeError):
                pass
        official = next((p for p in products if p.official), None)
        if official:
            gcd_url = f"https://www.comics.org/isbn/{code}/"
            dc_url = src.dc_product_url(series, year, official)
            urls = [gcd_url] + ([dc_url] if dc_url else [])
            pages = await asyncio.gather(*(fetch(url) for url in urls))
            printed = read_index(src.Page(pages[0]), official, series, year, gcd_url)
            if printed:
                products.append(printed)
            if dc_url:
                dc = src.parse_dc_contents(src.Page(pages[1]), series, year, official, dc_url)
                if dc:
                    products.append(dc)
    # Retain genuinely different contents so the operator, not a guessed
    # preference, chooses which list to use. Prefer the corroborated copy.
    distinct = {}
    for p in sorted(products, key=lambda p: (not p.printed_index, not p.run_confirmed, not p.official)):
        if p.segments:
            distinct.setdefault((p.volume, statement(p, series, year)), p)
    return list(distinct.values()), diagnostics
