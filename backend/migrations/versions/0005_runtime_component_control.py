"""persist runtime component desired state and audit changes

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-06 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | Sequence[str] | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_COMPONENT_IDS = (
    "market_data_stream",
    "candle_aggregation",
    "market_scanner",
    "signal_persistence",
    "paper_trading",
)
_COMPONENT_CHECK = (
    "component_id IN (" + ", ".join(f"'{component_id}'" for component_id in _COMPONENT_IDS) + ")"
)


def upgrade() -> None:
    op.create_table(
        "runtime_component_settings",
        sa.Column("component_id", sa.String(length=32), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_by", sa.Text(), nullable=False),
        sa.CheckConstraint(
            _COMPONENT_CHECK,
            name=op.f("ck_runtime_component_settings_known_component"),
        ),
        sa.CheckConstraint(
            "version >= 0",
            name=op.f("ck_runtime_component_settings_non_negative_version"),
        ),
        sa.PrimaryKeyConstraint("component_id", name=op.f("pk_runtime_component_settings")),
    )
    op.create_table(
        "runtime_component_changes",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("component_id", sa.String(length=32), nullable=False),
        sa.Column("old_enabled", sa.Boolean(), nullable=True),
        sa.Column("new_enabled", sa.Boolean(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("actor", sa.String(length=64), nullable=False),
        sa.Column("request_id", sa.String(length=64), nullable=False),
        sa.Column("changed_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            _COMPONENT_CHECK,
            name=op.f("ck_runtime_component_changes_known_component"),
        ),
        sa.CheckConstraint(
            "version >= 1",
            name=op.f("ck_runtime_component_changes_positive_version"),
        ),
        sa.ForeignKeyConstraint(
            ["component_id"],
            ["runtime_component_settings.component_id"],
            name=op.f("fk_runtime_component_changes_component_id_runtime_component_settings"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_runtime_component_changes")),
    )


def downgrade() -> None:
    op.drop_table("runtime_component_changes")
    op.drop_table("runtime_component_settings")
