"""Bounded public catalog discovery; ISBN search results are hints, never proof.

Publisher/distributor paperback pages verify contents. An exact-run structured
Wikipedia table can supply review-only candidates when verification fails.
No AI service, scraping of search engines, credentials, or arbitrary URL fetching.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass, replace
from datetime import date, datetime
from html.parser import HTMLParser
from urllib.parse import parse_qs, quote, urlencode, urlsplit

import httpx


HOSTS = {"en.wikipedia.org", "openlibrary.org", "prhcomics.com",
         "www.penguinrandomhouseretail.com", "prhinternationalsales.com", "www.dc.com", "dc.com"}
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
        self.heading_offsets: list[tuple[str, int]] = []
        self._heading_start = 0
        self.links: list[tuple[str, str]] = []
        self.search_nonce = ""
        self._hidden = 0
        self._heading: list[str] | None = None
        self._link: tuple[str, list[str]] | None = None
        self.feed(source)
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag in {"head", "title", "script", "style", "noscript"}:
            self._hidden += 1
        if self._hidden:
            return
        if tag == "input":
            values = dict(attrs)
            if values.get("name") == "_wpnonce-search":
                self.search_nonce = values.get("value") or ""
        if tag == "h1":
            self._heading = []
            self._heading_start = len(self.parts)
        if tag == "a":
            self._link = (dict(attrs).get("href") or "", [])
        if tag in {"p", "div", "li", "br", "h1", "h2", "td", "tr", "section"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"head", "title", "script", "style", "noscript"} and self._hidden:
            self._hidden -= 1
            return
        if self._hidden:
            return
        if tag == "h1" and self._heading is not None:
            title = " ".join(" ".join(self._heading).split())
            if title:
                self.headings.append(title)
                self.heading_offsets.append((title, self._heading_start))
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
    official: bool = True
    author: str = ""
    run_confirmed: bool = False
    printed_index: bool = False

    @property
    def cover(self) -> str:
        return f"https://images.penguinrandomhouse.com/cover/{self.isbn}" if self.official else ""


@dataclass
class SearchResult:
    products: list[Product]
    run_identified: bool
    notices: list[str]
    succeeded: bool
    writers: tuple[str, ...] = ()


# Reviewed catalog errata are keyed by series run and paperback ISBN; this
# is not a heuristic that trims overlapping numbers. These printed-edition
# indexes disagree with outdated solicitations. Keep them review-only, even
# if an exact ISBN and date are known. Additional errata can use the same path.
PRINTED_ERRATA = {
    ("superman", 2023, "dc comics"): (
        Product(3, "The Dark Path", "9781779528537", "DC Comics", date(2024, 12, 17),
                "Superman #16–18; Knight Terrors: Superman #1–2",
                (Segment("Superman", (16, 17, 18)), Segment("Knight Terrors: Superman", (1, 2))),
                "https://www.comics.org/issue/2688529/", author="Joshua Williamson",
                official=False, run_confirmed=True, printed_index=True),
        Product(4, "Rise of the Superwoman", "9781799501817", "DC Comics", date(2025, 5, 27),
                "Superman #19–23; Superwoman Special #1 (confirm special placement in reading order)",
                (Segment("Superman", (19, 20)), Segment("Superwoman Special", (1,)),
                 Segment("Superman", (21, 22, 23))),
                "https://www.comics.org/issue/2742153/", author="Joshua Williamson",
                official=False, run_confirmed=True, printed_index=True),
    ),
}


def apply_printed_errata(products: list[Product], series: str, publisher: str, year: int | None) -> list[Product]:
    corrections = PRINTED_ERRATA.get((norm(series), year, norm(publisher)), ())
    if not corrections:
        return products
    # A different paperback ISBN from the same volume is not silently replaced.
    # We supersede only the documented edition (or an unverified wiki row).
    keys = {(p.volume, p.isbn) for p in corrections}
    return [p for p in products if (p.volume, p.isbn) not in keys] + list(corrections)


def trade_title(series: str, title: str) -> tuple[int, str] | None:
    m = re.fullmatch(r"(.+?)\s+vol(?:ume)?\.?\s*0*(\d+)(?:\s*[:\-–—]\s*(.+))?",
                     title.strip(), re.I)
    if not m or norm(m[1]) != norm(series):
        return None
    number = int(m[2])
    subtitle = m[3].strip() if m[3] else title.strip()
    if not 1 <= number <= 999999 or len(subtitle) > 230 or re.search(
        r"\b(?:deluxe|omnibus|compendium|hardcover|variant|box set|reprint|new edition|"
        r"direct market(?: exclusive)? edition)\b", subtitle, re.I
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


def collected_lines(body: list[str]) -> list[str]:
    # Preserve HTML paragraph boundaries and deduplicate responsive layouts.
    lines_text = "\n".join(" ".join(line.split()) for line in
                           " ".join(body).split("\n"))
    matches = re.findall(r"\bCollects[ \t]+([^.!?\n]{1,700})(?=[.!?\n]|$)",
                         lines_text, re.I)
    return list(dict.fromkeys(" ".join(m.split()) for m in matches))


def dc_product_url(series: str, year: int | None, product: Product) -> str | None:
    # A deterministic URL is only a lookup hint. The page itself must confirm
    # the series run, title, volume and paperback publication date.
    if not year or not product.official or not publisher_match(product.publisher, "DC Comics"):
        return None
    slug = "-".join(norm(series).split())
    title = "-".join(norm(product.title).split())
    if not slug or not title:
        return None
    suffix = title if trade_title(series, product.title) else f"{slug}-vol-{product.volume}-{title}"
    return f"https://www.dc.com/graphic-novels/{slug}-{year}/{suffix}"


def parse_dc_contents(page: Page, series: str, year: int, product: Product,
                      source: str) -> Product | None:
    """Supplement an ISBN-verified DC paperback with the publisher's contents.

    Never overwrite an existing distributor contents statement. Neither the
    guessed URL nor a similar title independently proves the edition.
    """
    if product.content or product.segments or not dc_product_url(series, year, product):
        return None
    heading = next(((h, i) for h, i in page.heading_offsets
                    if (parsed := trade_title(series, h))
                    and parsed[0] == product.volume
                    and norm(parsed[1]) == norm(product.title)), None)
    if heading is None:
        return None
    body = page.parts[heading[1]:]
    # Exclude recommendations from the page's evidence.
    end = next((i for i, part in enumerate(body)
                if norm(part) == "more from this series"), len(body))
    body = body[:end]
    header = " ".join(" ".join(body).split())
    run = re.search(r"\bSeries:\s*(.+?)\s+(?:U\.S\. Price:|On Sale Date:|Page Count:)",
                    header, re.I)
    if not run or norm(run[1]) != norm(f"{series} {year}"):
        return None
    stamp = re.search(r"\bOn Sale Date:\s*(?:[A-Za-z]+,\s*)?"
                      r"([A-Za-z]+\s+\d{1,2})(?:st|nd|rd|th)?,\s*(\d{4})",
                      header, re.I)
    if not stamp:
        return None
    matched_date = False
    for fmt in ("%B %d, %Y", "%b %d, %Y"):
        try:
            matched_date = datetime.strptime(f"{stamp[1]}, {stamp[2]}", fmt).date() == product.published
            break
        except ValueError:
            pass
    if not matched_date:
        return None
    lines = collected_lines(body)
    if len(lines) != 1:
        return None
    segments = parse_contents(series, lines[0])
    if not segments or not any(norm(seg.series) == norm(series) for seg in segments):
        return None
    return replace(product, content=lines[0], segments=segments, run_confirmed=True,
                   source=f"{product.source}; contents: {source}")


def edition_key(product: Product):
    return (product.isbn, product.volume, norm(product.title), norm(product.publisher),
            product.published)


def prefer_complete(products: list[Product]) -> list[Product]:
    # A mirror with no description is not a contradictory issue list. Keep
    # explicitly conflicting or partially parsed statements for manual review.
    complete = {edition_key(p) for p in products if p.segments}
    return [p for p in products if p.content or p.segments or edition_key(p) not in complete]


def parse_product(page: Page, series: str, publisher: str, isbn: str,
                  source: str) -> Product | None:
    heading = next(((h, i) for h, i in page.heading_offsets if trade_title(series, h)), None)
    if heading is None:
        return None
    title, start = heading
    parsed = trade_title(series, title)
    # The HTML <title>, breadcrumbs and menus can repeat the product title well
    # before the actual H1. Anchor on its *structural* position, not text.find().
    body = page.parts[start:]
    header = " ".join(" ".join(body).split())[:1400]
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
    author_match = re.search(
        r"\bAuthors?\s+(.+?)(?=\s+(?:Illustrated by|Add to Pull List|Added to Pull List|"
        r"Add to Wish List|Paperback|Trade Paperback|Softcover|Hardcover)\b)",
        header[:m.start()] + " " + m[1], re.I)
    author = author_match[1].strip() if author_match else ""
    # Product text is repeated by responsive layouts; require one distinct statement.
    # Preserve structural boundaries (including <br>) when a solicitation
    # omits its final period. A flattened description would consume the
    # following author bio and make the explicit issue list unparseable.
    lines = collected_lines(body)
    # Related recommendations generally have no descriptive text. If they do, do
    # not silently select a possibly unrelated contents statement.
    if len(lines) != 1:
        # Still expose this matching edition for manual review.
        return Product(*parsed, isbn, publisher, published, " / ".join(lines)[:800], (), source, author=author)
    line = lines[0]
    return Product(*parsed, isbn, publisher, published, line,
                   parse_contents(series, line), source, author=author)


def related_isbns(page: Page, series: str, exact_title: str | None = None) -> list[str]:
    codes = []
    for href, label in page.links:
        if not trade_title(series, label) or (exact_title and norm(label) != norm(exact_title)):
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
            if response.status_code == 403:
                _cooldown[host] = time.monotonic() + 900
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
    # ISBNs without a year anchor are low-priority hints, not run evidence.
    return list(reversed(isbn_codes(text)))[:MAX_HINTS], identified


class WikiTables(HTMLParser):
    """Small bounded HTML table reader, preserving rowspan/colspan and footnotes."""
    def __init__(self, html: str):
        super().__init__(convert_charrefs=True)
        self.tables = []
        self.depth = 0
        self.rows = None
        self.row = None
        self.cell = None
        self.skip = 0
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self.depth += 1
            if self.depth == 1:
                self.rows = []
            return
        if self.depth != 1:
            return
        if tag == "tr":
            self.row = []
        elif tag in {"td", "th"} and self.row is not None:
            attrs = dict(attrs)
            def span(name, limit):
                value = attrs.get(name) or "1"
                return max(1, min(int(value), limit)) if value.isdecimal() else 1
            self.cell = (span("rowspan", 50), span("colspan", 20), [])
        elif tag in {"sup", "script", "style"}:
            self.skip += 1
        elif tag == "br" and self.cell is not None:
            self.cell[2].append(" ")

    def handle_endtag(self, tag):
        if tag == "table":
            if self.depth == 1 and self.rows and len(self.tables) < 100:
                self.tables.append(self.rows)
            self.depth = max(0, self.depth - 1)
            return
        if self.depth != 1:
            return
        if tag in {"sup", "script", "style"}:
            self.skip = max(0, self.skip - 1)
        elif tag in {"td", "th"} and self.cell is not None and self.row is not None:
            rs, cs, parts = self.cell
            self.row.append((rs, cs, " ".join("".join(parts).split())))
            self.cell = None
        elif tag == "tr" and self.rows is not None and self.row is not None:
            if len(self.rows) < 500:
                self.rows.append(self.row)
            self.row = None

    def handle_data(self, data):
        if self.depth == 1 and self.cell is not None and not self.skip:
            self.cell[2].append(data)


def expand_rows(rows):
    """Expand merged cells; do not shift a paperback ISBN into a hardcover row."""
    carried = {}
    for row in rows:
        values = {i: value for i, (n, value) in carried.items()}
        carried = {i: (n - 1, value) for i, (n, value) in carried.items() if n > 1}
        col = 0
        for rs, cs, value in row:
            while col in values:
                col += 1
            if col + cs > 32:
                break
            for i in range(col, col + cs):
                values[i] = value
                if rs > 1:
                    carried[i] = (rs - 1, value)
            col += cs
        yield [values.get(i, "") for i in range(max(values, default=-1) + 1)]


def wiki_products(obj: dict, series: str, publisher: str, year: int | None) -> list[Product]:
    """Strict structured fallback. No estimated ranges, hardcover or unknown edition."""
    _, identified = wiki_hints(obj, series, year)
    if not identified:
        return []
    parsed = obj.get("parse", {})
    html = parsed.get("text", "")
    # Verify publisher belongs to the exact run, rather than an unrelated table.
    lead = norm(Page(html).text[:3500])
    pub = norm(publisher).removesuffix(" comics")
    if not pub or not re.search(r"\b" + re.escape(pub) + r"\b", lead):
        return []
    source = "https://en.wikipedia.org/wiki/" + quote(str(parsed["title"]).replace(" ", "_"), safe="")
    results = []
    for table in WikiTables(html).tables:
        cols = None
        for row in expand_rows(table):
            labels = ["#" if c.strip() == "#" else norm(c) for c in row]
            if cols is None:
                keys = [
                    {"#", "no", "number", "vol", "volume"},
                    {"title", "collection", "volume title"},
                    {"material collected", "collected material", "contents", "issues collected"},
                    {"format", "edition", "binding"},
                    {"released", "release date", "publication date", "published"},
                    {"isbn", "isbn 13"},
                ]
                # A recognized collected-edition header must identify every column.
                if all(any(c in names for c in labels) for names in keys):
                    indexes = [next(i for i, c in enumerate(labels) if c in names) for names in keys]
                    if len(set(indexes)) == len(keys):
                        cols = indexes
                continue
            if max(cols) >= len(row):
                continue
            volume, title, content, fmt, released, isbn = (row[i] for i in cols)
            if not volume.isdecimal() or not 1 <= int(volume) <= 999999 or not title or len(title) > 230:
                continue
            if norm(fmt) not in {"tpb", "trade paperback", "paperback", "softcover"}:
                continue
            if re.search(r"\b(?:deluxe|omnibus|compendium|variant|box set|new edition)\b", title, re.I):
                continue
            codes = isbn_codes(isbn)
            segments = parse_contents(series, content)
            if len(codes) != 1 or not segments or not any(norm(seg.series) == norm(series) for seg in segments):
                continue
            pubdate = None
            for pattern in ("%B %d, %Y", "%b %d, %Y", "%d %B %Y", "%d %b %Y", "%Y-%m-%d"):
                try:
                    pubdate = datetime.strptime(released.strip(), pattern).date()
                    break
                except ValueError:
                    pass
            if pubdate is None or (year is not None and pubdate.year < year):
                continue
            results.append(Product(int(volume), title, codes[0], publisher, pubdate,
                                   content, segments, source, official=False))
    return list(dict.fromkeys(results))


def author_matches(author: str, writers: tuple[str, ...]) -> bool:
    # Exact normalized name within the publisher's author field, not a mention
    # in the description, recommendations or a character name.
    return any(norm(w) and re.search(r"\b" + re.escape(norm(w)) + r"\b", norm(author))
               for w in writers)


async def search(series: str, publisher: str, year: int | None,
                 known: list[str], writers: tuple[str, ...] = ()) -> SearchResult:
    """Wikipedia/Open Library seed ISBNs; PRH confirms cataloged products.

    Related publisher product links and known ISBNs also surface future trades
    that are not yet indexed by the public bibliographic sources.
    """
    known = list(dict.fromkeys(code for code in known if code in isbn_codes(code)))
    hints = known[:2]
    direct: list[str] = []
    loose_hints: list[str] = []
    notices: list[str] = []
    products: list[Product] = []
    fallback: list[Product] = []
    identified = False
    succeeded = False
    deadline = time.monotonic() + 110
    async with httpx.AsyncClient(timeout=7, trust_env=False, follow_redirects=False,
                                 headers={"User-Agent": "Pullbox/1.3 TPB catalog discovery "
                                          "(self-hosted comic library)"}) as client:
        for title in [f"{series} ({year} comic book)", series] if year else [series]:
            try:
                obj = json.loads(await read(client, "https://en.wikipedia.org/w/api.php?" + urlencode(
                    {"action": "parse", "page": title, "prop": "text", "redirects": 1,
                     "format": "json", "formatversion": 2})))
                codes, tied = wiki_hints(obj, series, year)
                (hints if tied else loose_hints).extend(codes)
                fallback.extend(wiki_products(obj, series, publisher, year))
                identified |= tied
                succeeded |= "parse" in obj
                if tied:
                    break
            except (ValueError, httpx.HTTPError, KeyError, TypeError):
                notices.append("Wikipedia unavailable")
                break
        # The MediaWiki API can be blocked while the ordinary article is
        # accessible. Use the actual article heading to preserve exact run matching.
        if not hints or not identified:
            for title in [f"{series} ({year} comic book)", series] if year else [series]:
                try:
                    article = await read(client, "https://en.wikipedia.org/wiki/" +
                                         quote(title.replace(" ", "_"), safe=""))
                    page = Page(article)
                    obj = {"parse": {"title": next(iter(page.headings), ""), "text": article}}
                    codes, tied = wiki_hints(obj, series, year)
                    fallback.extend(wiki_products(obj, series, publisher, year))
                    (hints if tied else loose_hints).extend(codes)
                    identified |= tied
                    succeeded |= bool(codes or tied)
                    if tied:
                        break
                except (ValueError, httpx.HTTPError, KeyError, TypeError):
                    notices.append("Wikipedia article fallback unavailable")
                    break
        # Search the distributor itself when the first issue's writer is known
        # or the bibliographic sources cannot tie the title to a specific run.
        # PRH's public search form includes a page-specific WordPress nonce.
        if writers or not identified:
            try:
                home = Page(await read(client, "https://prhcomics.com/"))
                query = f"{series} {writers[0]}" if writers else f"{series} Vol."
                params = {"s": query}
                if home.search_nonce:
                    params["_wpnonce-search"] = home.search_nonce
                listing = Page(await read(client, "https://prhcomics.com/?" + urlencode(params)))
                direct.extend(related_isbns(listing, series))
                succeeded |= bool(direct)
            except (ValueError, httpx.HTTPError, KeyError, TypeError):
                notices.append("Publisher title search unavailable")
        try:
            obj = json.loads(await read(client, "https://openlibrary.org/search.json?" + urlencode(
                {"title": series, "fields": "title,isbn,first_publish_year", "limit": 35, "lang": "en",
                 **({"author": writers[0]} if writers else {})})))
            for item in obj.get("docs", []):
                first_year = item.get("first_publish_year")
                if isinstance(first_year, int) and year and first_year < year:
                    continue
                if trade_title(series, str(item.get("title", ""))):
                    hints.extend(isbn_codes(" ".join(str(x) for x in item.get("isbn", [])[:15])))
            succeeded = True
        except (ValueError, httpx.HTTPError, KeyError, TypeError):
            notices.append("Open Library unavailable")
        # Prioritize established editions and new related links over stale ISBNs.
        primary = list(dict.fromkeys(known[:2] + direct + [p.isbn for p in reversed(fallback)] + known[2:]))
        pending = list(dict.fromkeys(primary + hints + loose_hints))[:MAX_HINTS]
        primary_set = set(primary)
        visited: set[str] = set()
        dc_checked: set[tuple] = set()
        while pending and len(visited) < MAX_PRODUCTS and time.monotonic() < deadline:
            code = pending.pop(0)
            if code in visited:
                continue
            visited.add(code)
            first_product = len(products)
            for host in ("prhcomics.com", "www.penguinrandomhouseretail.com", "prhinternationalsales.com"):
                if host == "prhinternationalsales.com" and any(p.isbn == code and p.segments for p in products):
                    continue
                if time.monotonic() >= deadline:
                    notices.append("Catalog search time limit reached")
                    break
                url = f"https://{host}/book/?isbn={code}"
                try:
                    page = Page(await read(client, url))
                    product = parse_product(page, series, publisher, code, url)
                    if product and (year is None or product.published.year >= year):
                        products.append(product)
                        succeeded = True
                    # A related-edition link often points to the hardcover
                    # only; inspect that product for its paperback sibling.
                    # Such pages are hints, never accepted as paperback evidence.
                    heading = next((h for h in page.headings if trade_title(series, h)), None)
                    if heading:
                        siblings = [c for c in related_isbns(page, series, heading) if c not in visited]
                        more = [c for c in related_isbns(page, series) if c not in visited]
                        targeted = [c for c in pending if c in primary_set]
                        # Sibling formats and explicit edition seeds come before
                        # incidental recommendations, which can otherwise exhaust
                        # the bounded scan after an operator clears a large map.
                        pending = list(dict.fromkeys(siblings + targeted + more + pending))[:MAX_HINTS]
                    # Avoid querying every mirror of a definite hardcover when
                    # its sibling format is already queued. A broken paperback
                    # parser must still be allowed to try the other storefronts.
                    if heading and not product and siblings:
                        break
                    # Check both distributor views for conflicting contents.
                except (ValueError, httpx.HTTPError, KeyError, TypeError) as exc:
                    reason = (f"HTTP {exc.response.status_code}" if isinstance(exc, httpx.HTTPStatusError)
                              else str(exc) if isinstance(exc, ValueError) else type(exc).__name__)
                    # A missing ISBN is an ordinary candidate miss, not a catalog
                    # outage. A real 403/429 or connection error remains visible.
                    if not (isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 404):
                        notices.append(f"{host}: {reason[:100]}")
            # Check the original publisher for incomplete distributor
            # descriptions while this ISBN is still in scope, within the same
            # deadline and throttled allowlist as the other catalogs.
            candidates = prefer_complete(products[first_product:])
            for product in tuple(candidates):
                if product.content or product.segments or not year:
                    continue
                key = edition_key(product)
                url = dc_product_url(series, year, product)
                if not url or key in dc_checked or time.monotonic() >= deadline:
                    continue
                dc_checked.add(key)
                try:
                    supplement = parse_dc_contents(Page(await read(client, url)),
                                                   series, year, product, url)
                    if supplement:
                        candidates = [p for p in candidates if edition_key(p) != key or p.content or p.segments]
                        candidates.append(supplement)
                except (ValueError, httpx.HTTPError, KeyError, TypeError) as exc:
                    if not (isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 404):
                        notices.append("DC publisher contents unavailable")
            products[first_product:] = candidates
        if pending:
            if time.monotonic() >= deadline:
                notices.append("Catalog search time limit reached")
            else:
                notices.append("Catalog search limit reached; additional editions may require review")
        if not hints and not direct and not loose_hints:
            notices.append("No matching ISBNs found in public bibliographic sources")
        elif not products:
            notices.append(f"No matching publisher paperback found among {len(visited)} ISBN(s) checked")
        # Prefer the official data. A table row only fills a missing volume; it
        # cannot override an official disagreement or a partially parsed listing.
        verified_volumes = {p.volume for p in products}
        proposed = [p for p in fallback if p.volume not in verified_volumes]
        if proposed:
            products.extend(proposed)
            notices.append("Collected-edition table used as review-only fallback; confirm before assembly")
    return SearchResult(products, identified, list(dict.fromkeys(notices)), succeeded, writers)
