"""persist offline backtest jobs and compact reports

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-08 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0007"
down_revision: str | Sequence[str] | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "backtest_jobs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("market", sa.String(length=64), nullable=False),
        sa.Column("instrument_id", sa.Uuid(), nullable=False),
        sa.Column("timeframe", sa.String(length=8), nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("range_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("range_end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("requested_by", sa.String(length=64), nullable=False),
        sa.Column("request_payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("report", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'succeeded', 'failed')",
            name=op.f("ck_backtest_jobs_valid_status"),
        ),
        sa.CheckConstraint("range_end > range_start", name=op.f("ck_backtest_jobs_valid_range")),
        sa.CheckConstraint(
            "timeframe = '1m' AND source = 'bitvavo_history'",
            name=op.f("ck_backtest_jobs_supported_market_data"),
        ),
        sa.CheckConstraint(
            "error_code IS NULL OR error_code IN "
            "('interrupted', 'no_candles', 'incomplete_candle_series', "
            "'invalid_backtest_input', 'simulation_failed', 'report_failed', "
            "'store_unavailable', 'internal_error')",
            name=op.f("ck_backtest_jobs_valid_error_code"),
        ),
        sa.CheckConstraint(
            "(status = 'queued' AND started_at IS NULL AND finished_at IS NULL "
            "AND report IS NULL AND error_code IS NULL) OR "
            "(status = 'running' AND started_at IS NOT NULL AND finished_at IS NULL "
            "AND report IS NULL AND error_code IS NULL) OR "
            "(status = 'succeeded' AND started_at IS NOT NULL AND finished_at IS NOT NULL "
            "AND report IS NOT NULL AND error_code IS NULL) OR "
            "(status = 'failed' AND finished_at IS NOT NULL AND report IS NULL "
            "AND error_code IS NOT NULL)",
            name=op.f("ck_backtest_jobs_valid_result_state"),
        ),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["instruments.id"],
            name=op.f("fk_backtest_jobs_instrument_id_instruments"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_backtest_jobs")),
    )
    op.create_index("ix_backtest_jobs_created_at", "backtest_jobs", ["created_at"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_backtest_jobs_created_at", table_name="backtest_jobs")
    op.drop_table("backtest_jobs")
