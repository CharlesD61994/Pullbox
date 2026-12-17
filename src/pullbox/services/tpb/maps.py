"""Resolve numbers once at review time. Never infer gaps or silently remap IDs."""

import hashlib
import json
import re
from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, field_validator
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.models.issue import Issue, IssueStatus, IssueType
from pullbox.models.library import LibraryFile, LibraryRoot
from pullbox.models.series import Series
from pullbox.models.tpb import TPBState

type Record = dict[str, Any]
Mode = Literal["legacy", "issues", "tpbs", "latest"]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, str_max_length=4000)


class Preferences(Strict):
    enabled: bool = False
    automatic: bool = False
    mode: Mode = "legacy"
    staging: str = Field("tpb", pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    discover: bool = False
    apply: bool = True
    embed: bool = True
    batch: bool = True
    retry: bool = False
    preserve: bool = True
    verify_pages: bool = True
    komga: bool = False


class Ref(Strict):
    comicvine_id: PositiveInt | None = None
    issue_id: PositiveInt | None = None
    series_id: PositiveInt | None = None
    number: str | None = None


class Book(Strict):
    volume: PositiveInt = Field(le=999999)
    title: str = Field(min_length=1, max_length=230)
    isbn: str = ""
    publisher: str = ""
    language: str = Field("en", pattern="^[a-z]{2}$")
    edition: Literal["paperback", "hardcover", "deluxe", "omnibus", "compendium", "variant"] = (
        "paperback"
    )
    published: date | None = None
    collection_cv: PositiveInt | None = None
    publisher_cover: str = ""
    summary: str = ""
    creators: dict[
        Literal["Writer", "Penciller", "Inker", "Colorist", "CoverArtist", "Editor", "Letterer"],
        str,
    ] = Field(default_factory=dict)
    confidence: Literal["manual", "estimated", "verified"] = "manual"
    evidence: str = ""
    missing_extras: str = ""
    issues: list[Ref] = Field(default_factory=list, max_length=500)
    issue_range: tuple[int, int] | None = None

    @field_validator("isbn")
    @classmethod
    def isbn_checksum(cls, value: str) -> str:
        code = re.sub(r"[\s-]", "", value.upper())
        if not code:
            return ""
        if re.fullmatch(r"\d{9}[\dX]", code):
            if sum((10 - i) * (10 if n == "X" else int(n)) for i, n in enumerate(code)) % 11:
                raise ValueError("Invalid ISBN-10")
            code = "978" + code[:9]
            code += str(-sum(int(n) * (1 + 2 * (i % 2)) for i, n in enumerate(code)) % 10)
        if (
            not re.fullmatch(r"97[89]\d{10}", code)
            or sum(int(n) * (1 + 2 * (i % 2)) for i, n in enumerate(code)) % 10
        ):
            raise ValueError("Invalid ISBN-13")
        return code


class Draft(Strict):
    revision: int = 0
    mode: Mode | None = None
    books: list[Book] = Field(max_length=500)
    token: str = ""


def digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


async def state(db: AsyncSession, key: str) -> Record:
    row = await db.scalar(select(TPBState).where(TPBState.key == key))
    return row.value if row else {}


async def put(db: AsyncSession, key: str, value: Record) -> None:
    row = await db.scalar(select(TPBState).where(TPBState.key == key))
    if row:
        row.value = value
    else:
        db.add(TPBState(key=key, value=value))


async def preferences(db: AsyncSession) -> Preferences:
    return Preferences.model_validate(await state(db, "settings"))


async def catalog(db: AsyncSession, sid: int, refs: list[Ref]) -> dict[int, Record]:
    ids = {r.issue_id for r in refs if r.issue_id}
    cvs = {r.comicvine_id for r in refs if r.comicvine_id}
    q = (
        select(
            Issue.id,
            Issue.comicvine_id,
            Issue.issue_number_text,
            Issue.issue_type,
            Issue.status,
            Issue.title,
            Series.id,
            Series.title,
            Series.monitored,
            LibraryFile.id,
            LibraryRoot.enabled,
        )
        .join(Series, Series.id == Issue.series_id)
        .outerjoin(LibraryFile, LibraryFile.issue_id == Issue.id)
        .outerjoin(LibraryRoot, LibraryRoot.id == LibraryFile.library_root_id)
        .where(or_(Series.id == sid, Issue.id.in_(ids), Issue.comicvine_id.in_(cvs)))
        .order_by(Issue.issue_number, Issue.id)
    )
    items = {}
    for i, cv, n, kind, status, title, series, name, monitored, file, enabled in await db.execute(
        q
    ):
        duplicate = i in items
        items[i] = dict(
            issue_id=i,
            comicvine_id=cv,
            number=n,
            kind=kind.value,
            status=status.value,
            title=title,
            series_id=series,
            series=name,
            monitored=monitored,
            owned=status == IssueStatus.OWNED
            and file is not None
            and bool(enabled)
            and not duplicate,
            ambiguous=duplicate,
        )
    return items


def matches(ref: Record, item: Record | None) -> bool:
    return bool(item and all(item[k] == v for k, v in ref.items() if v is not None))


def resolve(draft: Draft, sid: int, items: dict[int, Record]) -> list[Record]:
    cvs = {x["comicvine_id"]: x for x in items.values() if x["comicvine_id"]}
    numbers = {
        x["number"]: x
        for x in items.values()
        if x["series_id"] == sid and x["kind"] == IssueType.ISSUE
    }
    count = 0
    volumes = set()
    result = []
    for b in draft.books:
        if b.volume in volumes:
            raise ValueError(f"Duplicate TPB {b.volume}")
        volumes.add(b.volume)
        if b.confidence == "verified" and not b.evidence:
            raise ValueError("Include the source for verified boundaries.")
        if bool(b.issues) == bool(b.issue_range):
            raise ValueError("Specify either ordered issues or one inclusive range.")
        selected = []
        if b.issue_range:
            lo, hi = b.issue_range
            if hi < lo or hi - lo >= 500:
                raise ValueError("Invalid range (maximum 500 issues).")
            for num in range(lo, hi + 1):
                if str(num) not in numbers:
                    raise ValueError(f"Missing regular issue #{num}. Use explicit identifiers.")
                selected.append(numbers[str(num)])
        for r in b.issues:
            found = cvs.get(r.comicvine_id) if r.comicvine_id else items.get(r.issue_id or -1)
            if not found or not matches(r.model_dump(), found):
                raise ValueError(
                    f"Unknown or conflicting issue in TPB {b.volume}: "
                    f"{r.model_dump(exclude_none=True)}"
                )
            selected.append(found)
        if len({x["issue_id"] for x in selected}) != len(selected):
            raise ValueError(f"Repeated issue in TPB {b.volume}")
        count += len(selected)
        if count > 5000:
            raise ValueError("Maximum 5,000 issue references per map.")
        row = b.model_dump(mode="json", exclude={"issue_range"})
        row["issues"] = [{k: x[k] for k in Ref.model_fields} for x in selected]
        result.append(row)
    return result


def edition_key(sid: int, book: Record) -> str:
    return digest(
        [
            sid,
            {
                k: book[k]
                for k in (
                    "volume",
                    "title",
                    "isbn",
                    "collection_cv",
                    "publisher",
                    "published",
                    "language",
                    "edition",
                    "publisher_cover",
                )
            },
        ]
    )


def build_key(sid: int, book: Record) -> str:
    return digest([sid, book])


def eligible(book: Record, items: dict[int, Record]) -> bool:
    return (
        bool(book["issues"])
        and book["confidence"] != "estimated"
        and all(
            matches(r, items.get(r["issue_id"])) and items[r["issue_id"]]["owned"]
            for r in book["issues"]
        )
    )
