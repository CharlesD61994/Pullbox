"""Reserve exact paths of locally published TPBs from native issue discovery.

A journal reservation is a classification, not proof of ownership. Even a
changed or corrupt artifact at a reserved path must not be matched as an issue.
The ownership service independently verifies archive integrity.
"""

from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.models.tpb import TPBState

from .maps import Record, digest


async def active_transfers(db: AsyncSession, sid: int | None = None) -> list[Record]:
    query = select(TPBState.key, TPBState.value).where(TPBState.key.startswith("transfer:"))
    if sid is not None:
        query = query.where(TPBState.value["review"]["series_id"].as_integer() == sid)
    rows = (await db.execute(query)).all()
    active: list[Record] = []
    for key, row in rows:
        if row.get("phase") not in {"prepared", "staged", "retiring", "retired", "restoring"}:
            continue
        review = row.get("review", {})
        token = review.get("token")
        if (
            not token
            or key != "transfer:" + token
            or digest({k: v for k, v in review.items() if k != "token"}) != token
        ):
            continue
        dest = review.get("destination")
        if not isinstance(dest, str):
            continue
        path = Path(dest)
        if path.is_absolute() and ".." not in path.parts and path.suffix.lower() == ".cbz":
            active.append(row)
    return active


async def reserved_paths(db: AsyncSession) -> frozenset[Path]:
    return frozenset(Path(row["review"]["destination"]) for row in await active_transfers(db))
