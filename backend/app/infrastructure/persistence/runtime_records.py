"""Runtime-control settings and append-only change history."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import Boolean, CheckConstraint, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.database import Base
from app.runtime_control.models import COMPONENTS

_COMPONENT_CHECK = (
    "component_id IN (" + ", ".join(f"'{component_id}'" for component_id in COMPONENTS) + ")"
)


class RuntimeComponentSettingRecord(Base):
    """Persisted desired state; environment settings remain the hard upper bound."""

    __tablename__ = "runtime_component_settings"
    __table_args__ = (
        CheckConstraint(_COMPONENT_CHECK, name="known_component"),
        CheckConstraint("version >= 0", name="non_negative_version"),
    )

    component_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean)
    version: Mapped[int] = mapped_column(Integer)
    updated_at: Mapped[datetime]
    updated_by: Mapped[str] = mapped_column(Text)


class RuntimeComponentChangeRecord(Base):
    """One audit row per desired-state change; application code only inserts rows."""

    __tablename__ = "runtime_component_changes"
    __table_args__ = (
        CheckConstraint(_COMPONENT_CHECK, name="known_component"),
        CheckConstraint("version >= 1", name="positive_version"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    component_id: Mapped[str] = mapped_column(
        String(32),
        ForeignKey("runtime_component_settings.component_id", ondelete="RESTRICT"),
    )
    old_enabled: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    new_enabled: Mapped[bool] = mapped_column(Boolean)
    version: Mapped[int] = mapped_column(Integer)
    actor: Mapped[str] = mapped_column(String(64))
    request_id: Mapped[str] = mapped_column(String(64))
    changed_at: Mapped[datetime]
