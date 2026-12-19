"""Conservative catalogue identity shared by discovery, maps and issue search."""

import re
from dataclasses import dataclass
from functools import lru_cache

from sqlalchemy import select

from pullbox.models.series import Series, SeriesType


def name_key(text: str) -> str:
    return " ".join(re.findall(r"\w+", text.casefold()))


YEAR = r"(?:19|20)\d{2}"
SPECIAL = r"annual|special|one shot"


@dataclass(frozen=True)
class Title:
    base: str
    year: int | None = None
    volume: int | None = None


@lru_cache(maxsize=4096)
def split_title(label: str) -> Title:
    """Keep numbers that are part of a proper title (e.g. Spider-Man 2099)."""
    label = label.strip()
    year = volume = None
    run = re.search(rf"\s*\(({YEAR})(?:\s*[-–—]\s*(?:{YEAR}|present|ongoing)?)?(?:\s+series)?\)\s*$", label, re.I)
    if run:
        year = int(run[1])
        label = label[: run.start()]
    base = name_key(label)
    vol = re.fullmatch(r"(.+) vol(?:ume)? (\d{1,3})", base)
    if vol:
        base, volume = vol[1], int(vol[2])
    special = re.fullmatch(rf"(.+) ({YEAR}) ({SPECIAL})", base)
    if special and not year:
        return Title(f"{special[1]} {special[3]}", int(special[2]), volume)
    special = re.fullmatch(rf"(.+ (?:{SPECIAL})) ({YEAR})", base)
    if special and not year:
        return Title(special[1], int(special[2]), volume)
    return Title(base, year, volume)


def external_name_parts(name: str) -> tuple[str, int | None]:
    t = split_title(name)
    return t.base, t.year


def external_name_matches(expected: str, title: str, year: int | None) -> bool:
    query, actual = split_title(expected), split_title(title)
    if not query.base or query.base in {"annual", "special", "one shot"}:
        return False
    if query.year and (
        query.year != (year or actual.year) or actual.year not in {None, query.year}
    ):
        return False
    # A volume ordinal alone does not identify a run. Require an alias
    # from the provider or an independent matching start year.
    if query.volume and query.volume != actual.volume and (not query.year or actual.volume):
        return False
    return query.base == actual.base


def is_parent(name: str, series: Series) -> bool:
    t = split_title(name)
    root = split_title(series.title)
    if t.year and t.year != (series.year_start or root.year):
        return False
    if root.volume and t.volume and root.volume != t.volume:
        return False
    return any(
        external_name_matches(name, alias, series.year_start)
        for alias in (series.title, *(series.alternate_names or []))
        if alias and split_title(alias).year in {None, series.year_start or root.year}
    )


def child_kind(name: str, parent: Series) -> str | None:
    """An annual can be represented inside the main series, or as its own run."""
    base = split_title(name).base
    for kind in ("annual", "special", "one shot"):
        if base == kind or base == f"{split_title(parent.title).base} {kind}":
            return kind.replace(" ", "_")
    return None


async def local_series(db, sid: int, names: list[str]) -> dict[str, list[int]]:
    """Resolve titles against runs, including runs without local issue rows."""
    if not names:
        return {}
    parent = await db.get(Series, sid)
    result = {name: [sid] for name in names if parent and is_parent(name, parent)}
    if len(result) == len(names):
        return result
    rows = (
        await db.execute(
            select(
                Series.id,
                Series.title,
                Series.year_start,
                Series.alternate_names,
                Series.series_type,
                Series.parent_series_id,
                Series.publisher_id,
            ).where(
                Series.series_type.in_(
                    [
                        SeriesType.STANDARD,
                        SeriesType.ANNUAL,
                        SeriesType.SPECIAL,
                        SeriesType.ONE_SHOT,
                    ]
                )
            )
        )
    ).all()
    index = {}
    for row in rows:
        for alias in (row.title, *(row.alternate_names or [])):
            if alias:
                index.setdefault(split_title(alias).base, []).append((row, alias))
    for name in names:
        if name in result:
            continue
        q = split_title(name)
        kind = child_kind(name, parent) if parent else None
        base = q.base
        if kind and base == kind.replace("_", " "):
            base = f"{split_title(parent.title).base} {base}"
        candidates = {}
        for row, alias in index.get(base, ()):
            if row.id == sid or (kind and row.parent_series_id not in {None, sid}):
                continue
            if kind and parent.publisher_id and row.publisher_id not in {None, parent.publisher_id}:
                continue
            if external_name_matches(name if base == q.base else base, alias, row.year_start):
                candidates[row.id] = row
        linked = [r.id for r in candidates.values() if r.parent_series_id == sid]
        result[name] = linked or sorted(candidates)
    return result
