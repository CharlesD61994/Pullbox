"""Versioned operator maps and durable, independent work records."""

from typing import Any

from sqlalchemy import JSON, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from pullbox.models.base import Base, IdentityMixin, TimestampMixin


class TPBPlan(Base, IdentityMixin, TimestampMixin):
    __tablename__ = "tpb_plans"
    series_id: Mapped[int] = mapped_column(ForeignKey("series.id", ondelete="CASCADE"), unique=True)
    revision: Mapped[int] = mapped_column()
    mode: Mapped[str | None] = mapped_column(String(20))
    books: Mapped[list[dict[str, Any]]] = mapped_column(JSON)
    __mapper_args__ = {"version_id_col": revision}  # noqa: RUF012


class TPBState(Base, IdentityMixin, TimestampMixin):
    """Separate keys for preferences, publication, and each edition's cover and build."""

    __tablename__ = "tpb_state"
    key: Mapped[str] = mapped_column(String(100), unique=True)
    revision: Mapped[int] = mapped_column()
    value: Mapped[dict[str, Any]] = mapped_column(JSON)
    __mapper_args__ = {"version_id_col": revision}  # noqa: RUF012
