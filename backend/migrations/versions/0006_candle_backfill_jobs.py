"""persist historical candle backfill jobs

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-07 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | Sequence[str] | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "candle_backfill_jobs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("market", sa.String(length=64), nullable=False),
        sa.Column("instrument_id", sa.Uuid(), nullable=False),
        sa.Column("timeframe", sa.String(length=8), nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("range_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("range_end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("cursor", sa.DateTime(timezone=True), nullable=False),
        sa.Column("fetched_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("inserted_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("duplicate_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("rejected_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("out_of_window_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("requested_by", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'succeeded', 'failed', 'cancelled')",
            name=op.f("ck_candle_backfill_jobs_valid_status"),
        ),
        sa.CheckConstraint(
            "fetched_count >= 0 AND inserted_count >= 0 AND duplicate_count >= 0 "
            "AND rejected_count >= 0 AND out_of_window_count >= 0",
            name=op.f("ck_candle_backfill_jobs_non_negative_counts"),
        ),
        sa.CheckConstraint(
            "range_end > range_start", name=op.f("ck_candle_backfill_jobs_valid_range")
        ),
        sa.CheckConstraint(
            "cursor >= range_start AND cursor <= range_end",
            name=op.f("ck_candle_backfill_jobs_valid_cursor"),
        ),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["instruments.id"],
            name=op.f("fk_candle_backfill_jobs_instrument_id_instruments"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_candle_backfill_jobs")),
    )
    op.create_index(
        "ix_candle_backfill_jobs_created_at", "candle_backfill_jobs", ["created_at"], unique=False
    )


def downgrade() -> None:
    op.drop_index("ix_candle_backfill_jobs_created_at", table_name="candle_backfill_jobs")
    op.drop_table("candle_backfill_jobs")
