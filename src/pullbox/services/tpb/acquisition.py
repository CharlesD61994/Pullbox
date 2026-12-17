"""Keep collection metadata available without acquiring TPB editions as issues."""

from sqlalchemy import exists, select

from pullbox.core.release_parser import parse_release_title
from pullbox.models.issue import Issue, IssueType
from pullbox.models.tpb import TPBState


def individual_target():
    """Preserve native collection searches when assembly is disabled."""
    enabled = exists().where(
        TPBState.key == "settings", TPBState.value["enabled"].as_boolean().is_(True)
    )
    return (Issue.issue_type != IssueType.TPB) | ~enabled


def is_trade(title: str) -> bool:
    parsed = parse_release_title(title)
    return bool(parsed and parsed.issue_type == IssueType.TPB)


async def acquisition_blocker(db, issue_id: int, *titles: str) -> str | None:
    """Recheck even manual, previously reviewed and direct-provider submissions."""
    from pullbox.config import get_settings

    from .ownership import PREFIX, verified_sources

    if await db.scalar(
        select(TPBState.id).where(TPBState.key == PREFIX + str(issue_id))
    ) and await verified_sources(db, get_settings().data_dir, {issue_id}):
        return "This issue is already in TPB recovery storage. Restore it before replacing it."
    if any(is_trade(title) for title in titles if title):
        if await db.scalar(
            select(TPBState.value["enabled"].as_boolean()).where(TPBState.key == "settings")
        ):
            return "TPB assembly accepts individual issue releases only."
    elif await db.scalar(select(Issue.id).where(Issue.id == issue_id, ~individual_target())):
        return "TPB assembly accepts individual issue targets only."
    return None
