"""Bounded public catalog discovery; ISBN search results are hints, never proof.

Publisher/distributor paperback pages verify contents. An exact-run structured
Wikipedia table can supply review-only candidates when verification fails.
No AI service, scraping of search engines, credentials, or arbitrary URL fetching.
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, replace
from datetime import date, datetime
from html.parser import HTMLParser
from urllib.parse import parse_qs, quote, urlsplit

import httpx

from .series_identity import split_title

HOSTS = {
    "www.googleapis.com",
    "www.comics.org",
    "comics.org",
    "en.wikipedia.org",
    "openlibrary.org",
    "prhcomics.com",
    "www.penguinrandomhouseretail.com",
    "prhinternationalsales.com",
    "www.dc.com",
    "dc.com",
}
MAX_PAGE = 5 * 1024 * 1024
MAX_PRODUCTS = 24
_last: dict[str, float] = {}
_cooldown: dict[str, float] = {}
ISBN = re.compile(r"\b97[89](?:[ \-–‐‑]?\d){10}\b")


def norm(value: str) -> str:
    return " ".join(re.findall(r"\w+", value.casefold()))


def isbn_codes(value: str) -> list[str]:
    codes = []
    for match in ISBN.finditer(value):
        code = re.sub(r"\D", "", match.group())
        if (
            len(code) == 13
            and code not in codes
            and sum(int(n) * (1 + 2 * (i % 2)) for i, n in enumerate(code)) % 10 == 0
        ):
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
    volume: int | None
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
    heading: str = ""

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

    continuation: dict | None = None
    progress: dict | None = None
    evidence: dict | None = None
    incomplete: bool = False


def primary_segment(series: str, label: str) -> bool:
    return split_title(series).base == split_title(label).base


EXCLUDED = re.compile(
    r"\b(?:deluxe|omnibus|compendium|hardcover|hardback|variant|facsimile|box set|"
    r"reprint|new edition|direct market|exclusive edition|compact comics|absolute edition|"
    r"oversized|anniversary edition|library edition|manga|coloring book|art book)\b",
    re.I,
)


def title_hint(series: str, title: str) -> bool:
    """A hint for prioritizing ISBNs, never evidence of membership."""
    return bool(norm(series) and f" {norm(series)} " in f" {norm(title)} ")


def trade_title(series: str, title: str, *, event: bool = False) -> tuple[int | None, str] | None:
    """Preserve a standalone title verbatim. Only explicit numbers are ordinals."""
    title = title.strip()
    if not title or len(title) > 230 or EXCLUDED.search(title):
        return None
    m = re.fullmatch(r"(.+?)\s+vol(?:ume)?\.?\s*#?\s*0*(\d+)(?:\s*[:\-–—]\s*(.+))?", title, re.I)
    if not m:
        if re.search(r"\bvol(?:ume)?\.?\s*#?\s*\d|#\s*\d", title, re.I):
            return None
        return (None, title) if event or title_hint(series, title) else None
    base = re.split(r"\s+by\s+", m[1], maxsplit=1, flags=re.I)[0]
    if not any(primary_segment(series, label) for label in (base, base.split(": ", 1)[-1])):
        # A crossover's own ordinal is part of its title, not a number in
        # this series. Admission still requires explicitly named issues.
        return (None, title) if event else None
    number = int(m[2])
    if not 1 <= number <= 999999:
        return None
    return number, m[3].strip() if m[3] else title


def contents_for_edition(series: str, line: str, volume: int | None) -> tuple[Segment, ...]:
    # "Collects #1-6" can only inherit a run from a numbered series heading.
    # An event has no implicit series. Retain explicit names in publisher order.
    line = re.sub(r"^the best[- ]?selling\s+", "", line, flags=re.I)
    segments = parse_contents(series if volume is not None else "", line)
    if volume is None and (
        any(not s.series for s in segments)
        or not any(primary_segment(series, s.series) for s in segments)
    ):
        return ()
    return segments


def parse_contents(series: str, line: str) -> tuple[Segment, ...]:
    """Only explicit complete issue ranges, including named crossovers.

    Do not guess from prose, partial stories, unnumbered material or ambiguous lists.
    An empty tuple means the official contents need manual review.
    """
    line = re.sub(r"^(?:collects|collecting)[:\s]+", "", line.strip(), flags=re.I).rstrip(".! ")
    # A publisher may append "the full <event> story" after the last
    # number. Never discard a free-form suffix that could contain more content.
    line = re.sub(
        r"(?<=\d)\s*(?:,|[—–-])\s*the (?:full|complete) [^#\d,;.!?]{1,150} story$",
        "",
        line,
        flags=re.I,
    )
    # Split only after an issue number so names containing "and" survive.
    line = re.sub(r"\s+#(?:#|s)\s*(?=\d)", " #", line, flags=re.I)
    line = re.sub(r"\s+issues?\s+(?=#)", " ", line, flags=re.I)
    line = re.sub(r"(?<=\d)\s*,\s*and\s+", ", ", line, flags=re.I)
    parts = re.split(r"(?<=\d)\s*(?:;|,|\band\b|&)\s*", line, flags=re.I)
    segments = []
    current = series
    for part in parts:
        # Marvel also uses "COLLECTING: Title (2024) 1-6".
        if "#" not in part:
            part = re.sub(r"(?<=\))\s+(?=\d{1,6}(?:\s*[–—-]\s*\d{1,6})?$)", " #", part)
        if segments and re.fullmatch(r"\d+(?:\s*[-–—]\s*\d+)?", part):
            part = "#" + part
        m = re.fullmatch(r"(?:(.+?)\s+)?#\s*(\d{1,6})\s*(?:[-–—−]\s*#?\s*(\d{1,6}))?", part)
        if not m:
            return ()
        name = (m[1] or "").strip()
        if name and norm(name) not in {"issue", "issues"}:
            if "#" in name or re.search(
                r"\b(?:material from|selected stories|parts of|excerpts? from|backup stories|selections? from|bonus material)\b",
                name,
                re.I,
            ):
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
    lines_text = "\n".join(" ".join(line.split()) for line in " ".join(body).split("\n"))
    matches = re.findall(
        r"\b(?:Collects|Collecting|Collected issues)[: \t]+((?:[^.!?\n]|\.(?=\s*\d|[A-Z]\.|\s+[A-Z][\w-]*\s+#)){1,1200})(?=[.!\n]|$)",
        lines_text,
        re.I,
    )
    # Exclude questions in the synopsis. Keep multiple statements for review.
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
    parsed = trade_title(series, product.title)
    if product.heading:
        suffix = "-".join(norm(product.heading).split())
    elif product.volume is None or (parsed and parsed[0] is not None):
        suffix = title
    else:
        suffix = f"{slug}-vol-{product.volume}-{title}"
    return f"https://www.dc.com/graphic-novels/{slug}-{year}/{suffix}"


def parse_dc_contents(
    page: Page, series: str, year: int, product: Product, source: str
) -> Product | None:
    """Supplement an ISBN-verified DC paperback with the publisher's contents.

    For events this provides independent run evidence. Keep both statements
    for conflict detection. A guessed URL does not prove the edition.
    """
    if product.volume is not None and (product.content or product.segments):
        return None
    if not dc_product_url(series, year, product):
        return None
    heading = next(
        (
            (h, i)
            for h, i in page.heading_offsets
            if (parsed := trade_title(series, h, event=product.volume is None))
            and parsed[0] == product.volume
            and norm(parsed[1]) == norm(product.title)
        ),
        None,
    )
    if heading is None:
        return None
    body = page.parts[heading[1] :]
    # Exclude recommendations from the page's evidence.
    end = next(
        (i for i, part in enumerate(body) if norm(part) == "more from this series"), len(body)
    )
    body = body[:end]
    header = " ".join(" ".join(body).split())
    run = re.search(
        r"\bSeries:\s*(.+?)\s+(?:U\.S\. Price:|On Sale Date:|Page Count:)", header, re.I
    )
    if not run or norm(run[1]) != norm(f"{series} {year}"):
        return None
    stamp = re.search(
        r"\bOn Sale Date:\s*(?:[A-Za-z]+,\s*)?"
        r"([A-Za-z]+\s+\d{1,2})(?:st|nd|rd|th)?,\s*(\d{4})",
        header,
        re.I,
    )
    if not stamp:
        return None
    matched_date = False
    for fmt in ("%B %d, %Y", "%b %d, %Y"):
        try:
            matched_date = (
                datetime.strptime(f"{stamp[1]}, {stamp[2]}", fmt).date() == product.published
            )
            break
        except ValueError:
            pass
    if not matched_date:
        return None
    lines = collected_lines(body)
    if len(lines) != 1:
        return None
    segments = contents_for_edition(series, lines[0], product.volume)
    if not segments or not any(primary_segment(series, seg.series) for seg in segments):
        return None
    return replace(
        product,
        content=lines[0],
        segments=segments,
        run_confirmed=True,
        source=f"{product.source}; contents: {source}",
    )


def edition_key(product: Product):
    return (
        product.isbn,
        product.volume,
        norm(product.title),
        norm(product.publisher),
        product.published,
    )


def prefer_complete(products: list[Product]) -> list[Product]:
    # A mirror with no description is not a contradictory issue list. Keep
    # explicitly conflicting or partially parsed statements for manual review.
    complete = {edition_key(p) for p in products if p.segments}
    return [p for p in products if p.content or p.segments or edition_key(p) not in complete]


def parse_product(
    page: Page, series: str, publisher: str, isbn: str, source: str
) -> Product | None:
    heading = next(
        ((h, i) for h, i in page.heading_offsets if trade_title(series, h, event=True)), None
    )
    if heading is None:
        return None
    title, start = heading
    parsed = trade_title(series, title, event=True)
    # The HTML <title>, breadcrumbs and menus can repeat the product title well
    # before the actual H1. Anchor on its *structural* position, not text.find().
    body = page.parts[start:]
    header = " ".join(" ".join(body).split())[:1800]
    if isbn not in isbn_codes(isbn) or re.search(
        r"\b(?:language\s*:\s*(?!english\b|en\b)[a-z]+|(?:french|german|spanish|italian) edition)\b",
        header,
        re.I,
    ):
        return None
    m = re.search(
        r"\b(Paperback|Hardcover|Hardback|Trade Paperback|Softcover|Ebook)\b"
        r"(.{0,500}?)\b(?:On sale|Published on|Available on)\s+"
        r"([A-Za-z]{3,9}\s+\d{1,2},\s+\d{4})\s*\|[^|]{0,80}\|\s*(97[89]\d{10})\b",
        header,
        re.I,
    )
    if not m or norm(m[1]) not in {"paperback", "trade paperback", "softcover"} or m[4] != isbn:
        return None
    # Publisher name must occur as its own phrase in the actual edition header.
    imprint = norm(m[2])
    accepted = {norm(publisher), norm(publisher).removesuffix(" comics")}
    if not any(key and re.search(r"\b" + re.escape(key) + r"\b", imprint) for key in accepted):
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
        header[: m.start()] + " " + m[1],
        re.I,
    )
    author = author_match[1].strip() if author_match else ""
    heading_label = (
        title
        if ":" in title.split(" Vol")[0] and not title.lower().startswith(series.lower())
        else ""
    )
    # Product text is repeated by responsive layouts; require one distinct statement.
    # Preserve structural boundaries (including <br>) when a solicitation
    # omits its final period. A flattened description would consume the
    # following author bio and make the explicit issue list unparseable.
    lines = collected_lines(body)
    # Related recommendations generally have no descriptive text. If they do, do
    # not silently select a possibly unrelated contents statement.
    if parsed[0] is None:
        if len(lines) == 1 and not contents_for_edition(series, lines[0], None):
            return None
        if len(lines) != 1 and not title_hint(series, title):
            return None
    if len(lines) != 1:
        # Still expose this matching edition for manual review.
        return Product(
            *parsed,
            isbn,
            publisher,
            published,
            " / ".join(lines)[:800],
            (),
            source,
            author=author,
            heading=heading_label,
        )
    line = lines[0]
    return Product(
        *parsed,
        isbn,
        publisher,
        published,
        line,
        contents_for_edition(series, line, parsed[0]),
        source,
        author=author,
        heading=heading_label,
    )


def related_isbns(
    page: Page, series: str, exact_title: str | None = None, *, listing=False
) -> list[str]:
    codes = []
    for href, label in page.links:
        if not trade_title(series, label, event=listing or bool(exact_title)) or (
            exact_title and norm(label) != norm(exact_title)
        ):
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
        # Reserve a host slot before yielding to a concurrent task.
        slot = max(time.monotonic(), _last.get(host, 0) + 1)
        _last[host] = slot
        delay = slot - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        if time.monotonic() < _cooldown.get(host, 0):
            raise ValueError("Catalog rate limited")
        async with client.stream("GET", u) as response:
            if response.status_code == 429:
                retry = response.headers.get("retry-after", "")
                _cooldown[host] = time.monotonic() + max(
                    60, min(int(retry) if retry.isdecimal() else 900, 86400)
                )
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
    if norm(title) != norm(series) and not (
        year and re.fullmatch(re.escape(series) + r"\s*\(" + str(year) + r"[^)]*\)", title, re.I)
    ):
        return [], False
    source = parsed.get("text", "")
    if not isinstance(source, str):
        return [], False
    page = Page(source)
    lead = page.text[:3500]
    identified = bool(
        year
        and re.search(
            r"(?:publication date|began publication|started publication|debuted|first published|"
            r"launched|first issue)\b.{0,100}\b" + str(year) + r"\b",
            lead,
            re.I,
        )
        and re.search(r"\bcomic(?: book)?s?\b", lead, re.I)
    )
    text = page.text
    # Prefer collected-edition table ISBNs, rather than references to unrelated books.
    marker = re.search(r"\bcollected editions\b", text, re.I)
    if marker:
        text = text[marker.end() :]
        end = re.search(r"\b(?:references|external links)\b", text, re.I)
        if end:
            text = text[: end.start()]
    # ISBNs without a year anchor are low-priority hints, not run evidence.
    return list(reversed(isbn_codes(text))), identified


class WikiTables(HTMLParser):
    """Small bounded HTML table reader, preserving rowspan/colspan and footnotes."""

    def __init__(self, html: str):
        super().__init__(convert_charrefs=True)
        self.tables = []
        self.truncated = False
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
            if self.depth == 1 and self.rows:
                if len(self.tables) < 100:
                    self.tables.append(self.rows)
                else:
                    self.truncated = True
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
            else:
                self.truncated = True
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
    source = "https://en.wikipedia.org/wiki/" + quote(
        str(parsed["title"]).replace(" ", "_"), safe=""
    )
    results = []
    tables = WikiTables(html)
    if tables.truncated:
        raise ValueError("Wikipedia table safety limit reached")
    for table in tables.tables:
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
                # A volume column is optional. The edition, date, ISBN and
                # explicit contents remain mandatory for a review candidate.
                if all(any(c in names for c in labels) for names in keys[1:]):
                    indexes = [
                        next((i for i, c in enumerate(labels) if c in names), -1) for names in keys
                    ]
                    if len(set(indexes)) == len(keys):
                        cols = indexes
                continue
            if max(cols) >= len(row):
                continue
            ordinal, title, content, fmt, released, isbn = (row[i] if i >= 0 else "" for i in cols)
            if not title or len(title) > 230 or EXCLUDED.search(title):
                continue
            if ordinal.isdecimal() and 1 <= int(ordinal) <= 999999:
                volume = int(ordinal)
            elif ordinal in {"", "-", "–", "—"}:
                parsed_title = trade_title(series, title, event=True)
                if not parsed_title:
                    continue
                volume, title = parsed_title
            else:
                continue
            if norm(fmt) not in {"tpb", "trade paperback", "paperback", "softcover"}:
                continue
            codes = isbn_codes(isbn)
            segments = contents_for_edition(series, content, volume)
            if (
                len(codes) != 1
                or not segments
                or not any(primary_segment(series, seg.series) for seg in segments)
            ):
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
            results.append(
                Product(
                    volume,
                    title,
                    codes[0],
                    publisher,
                    pubdate,
                    content,
                    segments,
                    source,
                    official=False,
                )
            )
    return list(dict.fromkeys(results))


def author_matches(author: str, writers: tuple[str, ...]) -> bool:
    # Exact normalized name within the publisher's author field, not a mention
    # in the description, recommendations or a character name.
    return any(
        norm(w) and re.search(r"\b" + re.escape(norm(w)) + r"\b", norm(author)) for w in writers
    )


async def search(
    series: str,
    publisher: str,
    year: int | None,
    known: list[str],
    writers: tuple[str, ...] = (),
    *,
    continuation: dict | None = None,
    local: list[dict] | None = None,
    cache: dict | None = None,
    checkpoint=None,
) -> SearchResult:
    """Execute one bounded slice. Never discard unexamined candidates."""
    from .catalog_scan import scan

    return await scan(
        series,
        publisher,
        year,
        known,
        writers,
        continuation=continuation,
        local=local,
        cache=cache,
        checkpoint=checkpoint,
    )
