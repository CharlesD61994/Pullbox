"""Bounded public catalog discovery; ISBN search results are hints, never proof.

Only a matching publisher/distributor paperback product page establishes contents.
No AI service, scraping of search engines, credentials, or arbitrary URL fetching.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass
from datetime import date, datetime
from html.parser import HTMLParser
from urllib.parse import parse_qs, quote, urlencode, urlsplit

import httpx


HOSTS = {"en.wikipedia.org", "openlibrary.org", "prhcomics.com",
         "www.penguinrandomhouseretail.com"}
MAX_PAGE = 5 * 1024 * 1024
MAX_PRODUCTS = 24
MAX_HINTS = 80
_last: dict[str, float] = {}
_cooldown: dict[str, float] = {}
ISBN = re.compile(r"\b97[89](?:[ \-–‐‑]?\d){10}\b")


def norm(value: str) -> str:
    return " ".join(re.findall(r"\w+", value.casefold()))


def isbn_codes(value: str) -> list[str]:
    codes = []
    for match in ISBN.finditer(value):
        code = re.sub(r"\D", "", match.group())
        if len(code) == 13 and sum(int(n) * (1 + 2 * (i % 2))
                                   for i, n in enumerate(code)) % 10 == 0:
            if code not in codes:
                codes.append(code)
    return codes


class Page(HTMLParser):
    """Extract visible text, headings and related-edition links from HTML."""

    def __init__(self, source: str):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.headings: list[str] = []
        self.links: list[tuple[str, str]] = []
        self._hidden = 0
        self._heading: list[str] | None = None
        self._link: tuple[str, list[str]] | None = None
        self.feed(source)
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "noscript"}:
            self._hidden += 1
        if self._hidden:
            return
        if tag == "h1":
            self._heading = []
        if tag == "a":
            self._link = (dict(attrs).get("href") or "", [])
        if tag in {"p", "div", "li", "br", "h1", "h2", "td", "tr", "section"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style", "noscript"} and self._hidden:
            self._hidden -= 1
            return
        if self._hidden:
            return
        if tag == "h1" and self._heading is not None:
            title = " ".join(" ".join(self._heading).split())
            if title:
                self.headings.append(title)
            self._heading = None
        if tag == "a" and self._link is not None:
            href, text = self._link
            self.links.append((href, " ".join(" ".join(text).split())))
            self._link = None
        if tag in {"p", "div", "li", "h1", "h2", "td", "tr", "section"}:
            self.parts.append("\n")

    def handle_data(self, data):
        if self._hidden:
            return
        self.parts.append(" ".join(data.split()))
        if self._heading is not None:
            self._heading.append(data)
        if self._link is not None:
            self._link[1].append(data)

    @property
    def text(self) -> str:
        return " ".join(" ".join(self.parts).split())


@dataclass(frozen=True)
class Segment:
    series: str
    numbers: tuple[int, ...]


@dataclass(frozen=True)
class Product:
    volume: int
    title: str
    isbn: str
    publisher: str
    published: date
    content: str
    segments: tuple[Segment, ...]
    source: str

    @property
    def cover(self) -> str:
        return f"https://images.penguinrandomhouse.com/cover/{self.isbn}"


@dataclass
class SearchResult:
    products: list[Product]
    run_identified: bool
    notices: list[str]
    succeeded: bool


def trade_title(series: str, title: str) -> tuple[int, str] | None:
    m = re.fullmatch(r"(.+?)\s+vol(?:ume)?\.?\s*0*(\d+)(?:\s*[:\-–—]\s*(.+))?",
                     title.strip(), re.I)
    if not m or norm(m[1]) != norm(series):
        return None
    number = int(m[2])
    subtitle = m[3].strip() if m[3] else title.strip()
    if not 1 <= number <= 999999 or len(subtitle) > 230 or re.search(
        r"\b(?:deluxe|omnibus|compendium|hardcover|variant|box set|reprint|new edition|"
        r"direct market edition)\b", subtitle, re.I
    ):
        return None
    return number, subtitle


def parse_contents(series: str, line: str) -> tuple[Segment, ...]:
    """Only explicit complete issue ranges, including named crossovers.

    Do not guess from prose, partial stories, unnumbered material or ambiguous lists.
    An empty tuple means the official contents need manual review.
    """
    line = re.sub(r"^collects\s+", "", line.strip(), flags=re.I).rstrip(". ")
    parts = re.split(r"\s*(?:;|,|\band\b|&)\s*", line, flags=re.I)
    segments = []
    current = series
    for part in parts:
        m = re.fullmatch(r"(?:(.+?)\s+)?#\s*(\d+)\s*(?:[-–—−]\s*#?\s*(\d+))?", part)
        if not m:
            return ()
        name = (m[1] or "").strip()
        if name and norm(name) not in {"issue", "issues"}:
            if norm(name).startswith(("material from ", "selected stories ", "parts of ")):
                return ()
            current = name
        lo, hi = int(m[2]), int(m[3] or m[2])
        if not 0 <= lo <= hi or hi - lo >= 100 or hi > 999999:
            return ()
        segments.append(Segment(current, tuple(range(lo, hi + 1))))
    refs = [(norm(s.series), n) for s in segments for n in s.numbers]
    return tuple(segments) if refs and len(refs) <= 500 and len(set(refs)) == len(refs) else ()


def publisher_match(a: str, b: str) -> bool:
    def key(s):
        return norm(s).removesuffix(" comics")
    return bool(a and b and key(a) == key(b))


def parse_product(page: Page, series: str, publisher: str, isbn: str,
                  source: str) -> Product | None:
    title = next((h for h in page.headings if trade_title(series, h)), "")
    parsed = trade_title(series, title)
    if not parsed:
        return None
    # Restrict edition evidence to the first product header, not recommendations.
    text = page.text
    start = text.find(title)
    header = text[start:start + 1400]
    m = re.search(r"\b(Paperback|Hardcover|Hardback|Trade Paperback|Softcover|Ebook)\b"
                  r"(.{0,500}?)\b(?:On sale|Published on|Available on)\s+"
                  r"([A-Za-z]{3,9}\s+\d{1,2},\s+\d{4})\s*\|[^|]{0,80}\|\s*(97[89]\d{10})\b",
                  header, re.I)
    if not m or norm(m[1]) not in {"paperback", "trade paperback", "softcover"} or m[4] != isbn:
        return None
    # Publisher name must occur as its own phrase in the actual edition header.
    imprint = norm(m[2])
    if not publisher or not re.search(r"\b" + re.escape(norm(publisher)) + r"\b", imprint):
        # Marvel and Marvel Comics, DC and DC Comics are equivalent imprints.
        if not publisher or not re.search(r"\b" + re.escape(norm(publisher).removesuffix(" comics"))
                                          + r"\b", imprint):
            return None
    try:
        published = datetime.strptime(m[3], "%b %d, %Y").date()
    except ValueError:
        try:
            published = datetime.strptime(m[3], "%B %d, %Y").date()
        except ValueError:
            return None
    # Product text is repeated by responsive layouts; require one distinct statement.
    # Preserve structural boundaries (including <br>) when a solicitation
    # omits its final period. A flattened description would consume the
    # following author bio and make the explicit issue list unparseable.
    lines_text = "\n".join(" ".join(line.split()) for line in
                           " ".join(page.parts).split("\n"))
    lines_start = lines_text.find(title)
    if lines_start >= 0:
        lines_text = lines_text[lines_start:]
    matches = re.findall(r"\bCollects[ \t]+([^.!?\n]{1,700})(?=[.!?\n]|$)",
                         lines_text, re.I)
    lines = list(dict.fromkeys(" ".join(m.split()) for m in matches))
    # Related recommendations generally have no descriptive text. If they do, do
    # not silently select a possibly unrelated contents statement.
    if len(lines) != 1:
        # Still expose this matching edition for manual review.
        return Product(*parsed, isbn, publisher, published, " / ".join(lines)[:800], (), source)
    line = lines[0]
    return Product(*parsed, isbn, publisher, published, line,
                   parse_contents(series, line), source)


def related_isbns(page: Page, series: str) -> list[str]:
    codes = []
    for href, label in page.links:
        if not trade_title(series, label):
            continue
        parts = urlsplit(href)
        if parts.path.rstrip("/") not in {"", "/book"}:
            continue
        for code in parse_qs(parts.query).get("isbn", []):
            if code in isbn_codes(code) and code not in codes:
                codes.append(code)
    return codes


async def _read(client: httpx.AsyncClient, url: str) -> str:
    """Fixed destinations, HTTPS only, limited redirects, throttling and response size."""
    for _ in range(4):
        u = httpx.URL(url)
        if u.scheme != "https" or u.host not in HOSTS or u.userinfo or u.port not in {None, 443}:
            raise ValueError("Unsupported catalog URL")
        host = u.host
        if time.monotonic() < _cooldown.get(host, 0):
            raise ValueError("Catalog rate limited")
        delay = _last.get(host, 0) + 1 - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        _last[host] = time.monotonic()
        async with client.stream("GET", u) as response:
            if response.status_code == 429:
                retry = response.headers.get("retry-after", "")
                _cooldown[host] = time.monotonic() + max(60, min(int(retry) if retry.isdecimal()
                                                               else 900, 86400))
                raise ValueError("Catalog rate limited")
            if response.is_redirect:
                url = str(u.join(response.headers["location"]))
                continue
            response.raise_for_status()
            data = bytearray()
            async for chunk in response.aiter_bytes(65536):
                data.extend(chunk)
                if len(data) > MAX_PAGE:
                    raise ValueError("Catalog response too large")
            return data.decode(response.encoding or "utf-8", errors="replace")
    raise ValueError("Too many catalog redirects")


async def read(client: httpx.AsyncClient, url: str) -> str:
    # HTTPX's timeout is per socket operation, not a whole document deadline.
    try:
        return await asyncio.wait_for(_read(client, url), timeout=9)
    except TimeoutError as exc:
        raise ValueError("Catalog request timed out") from exc


def wiki_hints(obj: dict, series: str, year: int | None) -> tuple[list[str], bool]:
    parsed = obj.get("parse", {})
    title = str(parsed.get("title", ""))
    if norm(title) != norm(series) and not (year and re.fullmatch(
        re.escape(series) + r"\s*\(" + str(year) + r"[^)]*\)", title, re.I
    )):
        return [], False
    source = parsed.get("text", "")
    if not isinstance(source, str):
        return [], False
    page = Page(source)
    lead = page.text[:3500]
    identified = bool(year and re.search(
        r"(?:publication date|began publication|started publication|debuted|first published|"
        r"launched|first issue)\b.{0,100}\b" + str(year) + r"\b", lead, re.I
    ) and re.search(r"\bcomic(?: book)?s?\b", lead, re.I))
    text = page.text
    # Prefer collected-edition table ISBNs, rather than references to unrelated books.
    marker = re.search(r"\bcollected editions\b", text, re.I)
    if marker:
        text = text[marker.end():]
        end = re.search(r"\b(?:references|external links)\b", text, re.I)
        if end:
            text = text[:end.start()]
    return list(reversed(isbn_codes(text)))[:MAX_HINTS], identified


async def search(series: str, publisher: str, year: int | None,
                 known: list[str]) -> SearchResult:
    """Wikipedia/Open Library seed ISBNs; PRH confirms cataloged products.

    Related publisher product links and known ISBNs also surface future trades
    that are not yet indexed by the public bibliographic sources.
    """
    known = list(dict.fromkeys(code for code in known if code in isbn_codes(code)))
    hints = known[:2]
    notices: list[str] = []
    products: list[Product] = []
    identified = False
    succeeded = False
    deadline = time.monotonic() + 110
    async with httpx.AsyncClient(timeout=7, trust_env=False, follow_redirects=False,
                                 headers={"User-Agent": "Pullbox/1.3 TPB catalog discovery "
                                          "(self-hosted comic library)"}) as client:
        for title in [series, f"{series} ({year} comic book)"] if year else [series]:
            try:
                obj = json.loads(await read(client, "https://en.wikipedia.org/w/api.php?" + urlencode(
                    {"action": "parse", "page": title, "prop": "text", "redirects": 1,
                     "format": "json", "formatversion": 2})))
                codes, tied = wiki_hints(obj, series, year)
                hints.extend(codes)
                identified |= tied
                succeeded |= "parse" in obj
                if codes or tied:
                    break
            except (ValueError, httpx.HTTPError, KeyError, TypeError):
                notices.append("Wikipedia unavailable")
                break
        # The MediaWiki API can be blocked while the ordinary article is
        # accessible. Use the actual article heading to preserve exact run matching.
        if not hints or not identified:
            try:
                article = await read(client, "https://en.wikipedia.org/wiki/" +
                                     quote(series.replace(" ", "_"), safe=""))
                page = Page(article)
                codes, tied = wiki_hints({"parse": {
                    "title": next(iter(page.headings), ""), "text": article}}, series, year)
                hints.extend(codes)
                identified |= tied
                succeeded |= bool(codes or tied)
            except (ValueError, httpx.HTTPError, KeyError, TypeError):
                notices.append("Wikipedia article fallback unavailable")
        try:
            obj = json.loads(await read(client, "https://openlibrary.org/search.json?" + urlencode(
                {"title": series, "fields": "title,isbn", "limit": 35, "lang": "en"})))
            for item in obj.get("docs", []):
                if trade_title(series, str(item.get("title", ""))):
                    hints.extend(isbn_codes(" ".join(str(x) for x in item.get("isbn", [])[:15])))
            succeeded = True
        except (ValueError, httpx.HTTPError, KeyError, TypeError):
            notices.append("Open Library unavailable")
        # Prioritize established editions and new related links over stale ISBNs.
        pending = list(dict.fromkeys(hints + known[2:]))[:MAX_HINTS]
        visited: set[str] = set()
        while pending and len(visited) < MAX_PRODUCTS and time.monotonic() < deadline:
            code = pending.pop(0)
            if code in visited:
                continue
            visited.add(code)
            for host in ("prhcomics.com", "www.penguinrandomhouseretail.com"):
                if time.monotonic() >= deadline:
                    notices.append("Catalog search time limit reached")
                    break
                url = f"https://{host}/book/?isbn={code}"
                try:
                    page = Page(await read(client, url))
                    product = parse_product(page, series, publisher, code, url)
                    if product:
                        products.append(product)
                        succeeded = True
                    # A related-edition link often points to the hardcover
                    # only; inspect that product for its paperback sibling.
                    # Such pages are hints, never accepted as paperback evidence.
                    if any(trade_title(series, h) for h in page.headings):
                        more = [c for c in related_isbns(page, series) if c not in visited]
                        pending = list(dict.fromkeys(pending + more))[:MAX_HINTS]
                    # Check both distributor views for conflicting contents.
                except (ValueError, httpx.HTTPError, KeyError, TypeError):
                    if "Publisher catalog unavailable or rate limited" not in notices:
                        notices.append("Publisher catalog unavailable or rate limited")
        if pending:
            notices.append("Catalog search limit reached; additional editions may require review")
        if not hints:
            notices.append("No matching ISBNs found in public bibliographic sources")
        elif not products:
            notices.append(f"No matching publisher paperback found among {len(visited)} ISBN(s) checked")
    return SearchResult(products, identified, list(dict.fromkeys(notices)), succeeded)
