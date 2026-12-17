"""Versioned operator maps and durable, independent work records."""

from typing import Any, ClassVar

from sqlalchemy import JSON, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from pullbox.models.base import Base


class TPBPlan(Base):
    __tablename__ = "tpb_plans"
    series_id: Mapped[int] = mapped_column(
        ForeignKey("series.id", ondelete="CASCADE"), primary_key=True
    )
    revision: Mapped[int] = mapped_column()
    mode: Mapped[str | None] = mapped_column(String(20))
    books: Mapped[list[dict[str, Any]]] = mapped_column(JSON)
    __mapper_args__: ClassVar[dict] = {"version_id_col": revision}


class TPBState(Base):
    """Separate keys for preferences, publication, and each edition's cover and build."""

    __tablename__ = "tpb_state"
    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    revision: Mapped[int] = mapped_column()
    value: Mapped[dict[str, Any]] = mapped_column(JSON)
    __mapper_args__: ClassVar[dict] = {"version_id_col": revision}
