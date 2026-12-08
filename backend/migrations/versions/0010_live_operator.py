"""Live operator workflow: stored proposals and manually released unknown orders.

TASK-025E1. A proposal holds the exact terms an operator may approve, at most one per stored
signal. An unknown order the operator confirmed never reached the exchange becomes
``released``; that status cannot be represented before this revision, so the downgrade stops
when such orders exist.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0010"
down_revision: str | Sequence[str] | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_AMOUNT = sa.Numeric(38, 18)
_UTC = sa.DateTime(timezone=True)
_STATUSES = (
    "'prepared', 'submitting', 'unknown', 'open', 'partially_filled', 'filled', "
    "'canceled', 'expired', 'rejected'"
)


def _order_status_constraint() -> str:
    """The stored name of the live order status check; callers pass it through ``op.f``."""
    for constraint in sa.inspect(op.get_bind()).get_check_constraints("live_orders"):
        if "'prepared'" in str(constraint["sqltext"]) and constraint["name"]:
            return str(constraint["name"])
    raise RuntimeError("live order status constraint not found")


def upgrade() -> None:
    op.drop_constraint(op.f(_order_status_constraint()), "live_orders", type_="check")
    op.create_check_constraint("status", "live_orders", f"status IN ({_STATUSES}, 'released')")
    op.create_table(
        "live_proposals",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("proposal_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("instrument_id", sa.Uuid(), nullable=False),
        sa.Column("source", sa.String(32), nullable=False),
        sa.Column("timeframe", sa.String(8), nullable=False),
        sa.Column("candle_open_time", _UTC, nullable=False),
        sa.Column("strategy_id", sa.String(64), nullable=False),
        sa.Column("strategy_version", sa.String(32), nullable=False),
        sa.Column("market", sa.String(24), nullable=False),
        sa.Column("amount", _AMOUNT, nullable=False),
        sa.Column("limit_price", _AMOUNT, nullable=False),
        sa.Column("max_total_cost", _AMOUNT, nullable=False),
        sa.Column("stop_trigger", _AMOUNT, nullable=False),
        sa.Column("trigger_reference", sa.String(16), nullable=False),
        sa.Column("take_profit", _AMOUNT, nullable=False),
        sa.Column("max_taker_fee_rate", _AMOUNT, nullable=False),
        sa.Column("risk_binding_hash", sa.String(64), nullable=False),
        sa.Column("risk_evaluated_at", _UTC, nullable=False),
        sa.Column("assessment", JSONB(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("entry_id", sa.Uuid(), sa.ForeignKey("live_orders.id"), unique=True),
        sa.Column("created_at", _UTC, nullable=False),
        sa.Column("expires_at", _UTC, nullable=False),
        sa.Column("updated_at", _UTC, nullable=False),
        sa.UniqueConstraint(
            "instrument_id",
            "source",
            "timeframe",
            "candle_open_time",
            "strategy_id",
            "strategy_version",
        ),
        sa.CheckConstraint(
            "amount > 0 AND limit_price > 0 AND max_total_cost > 0 AND stop_trigger > 0 "
            "AND stop_trigger < limit_price AND limit_price < take_profit "
            "AND max_taker_fee_rate >= 0 AND max_taker_fee_rate < 1",
            name="terms",
        ),
        sa.CheckConstraint(
            "risk_evaluated_at <= created_at AND created_at < expires_at "
            "AND created_at <= updated_at",
            name="times",
        ),
        sa.CheckConstraint(
            "(status IN ('pending', 'cancelled') AND entry_id IS NULL) OR "
            "(status = 'approved' AND entry_id IS NOT NULL)",
            name="status",
        ),
    )


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT count(*) FROM live_orders WHERE status = 'released'")):
        raise RuntimeError("released live orders cannot be represented before 0010")
    op.drop_table("live_proposals")
    op.drop_constraint(op.f(_order_status_constraint()), "live_orders", type_="check")
    op.create_check_constraint("status", "live_orders", f"status IN ({_STATUSES})")
