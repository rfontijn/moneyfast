"""create signals table

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-29 16:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0002"
down_revision: str | Sequence[str] | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "signals",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("instrument_id", sa.Uuid(), nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("timeframe", sa.String(length=8), nullable=False),
        sa.Column("candle_open_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("candle_close_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("signal_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("direction", sa.String(length=8), nullable=False),
        sa.Column("strategy_id", sa.String(length=64), nullable=False),
        sa.Column("strategy_version", sa.String(length=32), nullable=False),
        sa.Column("strategy_config", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("signal_config", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("reference_entry_price", sa.Numeric(precision=38, scale=18), nullable=False),
        sa.Column("stop_loss", sa.Numeric(precision=38, scale=18), nullable=False),
        sa.Column("take_profit", sa.Numeric(precision=38, scale=18), nullable=False),
        sa.Column("risk_per_unit", sa.Numeric(precision=38, scale=18), nullable=False),
        sa.Column("technical_score", sa.Integer(), nullable=False),
        sa.Column("score_trend", sa.Numeric(precision=38, scale=18), nullable=False),
        sa.Column("score_volume", sa.Numeric(precision=38, scale=18), nullable=False),
        sa.Column("score_rsi", sa.Numeric(precision=38, scale=18), nullable=False),
        sa.Column("supporting_indicators", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("explanation", sa.Text(), nullable=False),
        sa.Column("scan_id", sa.Uuid(), nullable=False),
        sa.Column(
            "recorded_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("direction = 'long'", name=op.f("ck_signals_long_direction")),
        sa.CheckConstraint(
            "technical_score BETWEEN 0 AND 100", name=op.f("ck_signals_technical_score_range")
        ),
        sa.CheckConstraint(
            "score_trend BETWEEN 0 AND 1", name=op.f("ck_signals_score_trend_range")
        ),
        sa.CheckConstraint(
            "score_volume BETWEEN 0 AND 1", name=op.f("ck_signals_score_volume_range")
        ),
        sa.CheckConstraint("score_rsi BETWEEN 0 AND 1", name=op.f("ck_signals_score_rsi_range")),
        sa.CheckConstraint("stop_loss > 0", name=op.f("ck_signals_positive_stop_loss")),
        sa.CheckConstraint(
            "stop_loss < reference_entry_price AND reference_entry_price < take_profit",
            name=op.f("ck_signals_price_levels"),
        ),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["instruments.id"],
            name=op.f("fk_signals_instrument_id_instruments"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_signals")),
        sa.UniqueConstraint(
            "instrument_id",
            "source",
            "timeframe",
            "candle_open_time",
            "strategy_id",
            "strategy_version",
            name="uq_signals_instrument_source_timeframe_open_time_strategy",
        ),
    )
    op.create_index(
        "ix_signals_instrument_timeframe_signal_time",
        "signals",
        ["instrument_id", "timeframe", "signal_time"],
        unique=False,
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("ix_signals_instrument_timeframe_signal_time", table_name="signals")
    op.drop_table("signals")
