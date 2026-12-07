"""Create the isolated live ledger, disabled by default."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision: str = "0008"
down_revision: str | Sequence[str] | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_AMOUNT = sa.Numeric(38, 18)
_UTC = sa.DateTime(timezone=True)


def upgrade() -> None:
    state = op.create_table(
        "live_state",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="disabled"),
        sa.Column("block_reasons", ARRAY(sa.String(32)), nullable=False, server_default="{}"),
        sa.CheckConstraint("id = 1", name="singleton"),
        sa.CheckConstraint("status IN ('disabled', 'armed', 'blocked')", name="status"),
        sa.CheckConstraint("status = 'blocked' OR cardinality(block_reasons) = 0", name="reasons"),
    )
    op.bulk_insert(state, [{"id": 1}])
    op.create_table(
        "live_allocation_policy",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("cap_quote", _AMOUNT, nullable=False),
        sa.Column("quote_asset", sa.String(3), nullable=False),
        sa.CheckConstraint("id = 1", name="singleton"),
        sa.CheckConstraint("cap_quote > 0 AND quote_asset = 'EUR'", name="cap"),
    )
    op.create_table(
        "live_approvals",
        sa.Column("proposal_hash", sa.String(64), primary_key=True),
        sa.Column("operator_id", sa.String(64), nullable=False),
        sa.Column("market", sa.String(24), nullable=False),
        sa.Column("amount", _AMOUNT, nullable=False),
        sa.Column("max_limit_price", _AMOUNT, nullable=False),
        sa.Column("max_total_cost", _AMOUNT, nullable=False),
        sa.Column("stop_trigger", _AMOUNT, nullable=False),
        sa.Column("trigger_reference", sa.String(16), nullable=False),
        sa.Column("take_profit", _AMOUNT, nullable=False),
        sa.Column("expires_at", _UTC, nullable=False),
        sa.Column("approved_at", _UTC, nullable=False),
        sa.CheckConstraint(
            "amount > 0 AND max_total_cost > 0 AND stop_trigger > 0 "
            "AND stop_trigger < max_limit_price AND max_limit_price < take_profit",
            name="terms",
        ),
        sa.CheckConstraint("approved_at < expires_at", name="validity"),
    )
    op.create_table(
        "live_orders",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("client_order_id", sa.Uuid(), nullable=False, unique=True),
        sa.Column("market", sa.String(24), nullable=False),
        sa.Column("exchange_order_id", sa.String(64)),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("side", sa.String(4), nullable=False),
        sa.Column("order_type", sa.String(16), nullable=False),
        sa.Column("time_in_force", sa.String(3)),
        sa.Column("amount", _AMOUNT, nullable=False),
        sa.Column("limit_price", _AMOUNT),
        sa.Column("trigger_price", _AMOUNT),
        sa.Column("trigger_reference", sa.String(16)),
        sa.Column(
            "approval_hash",
            sa.String(64),
            sa.ForeignKey("live_approvals.proposal_hash"),
            unique=True,
        ),
        sa.Column("entry_id", sa.Uuid(), sa.ForeignKey("live_orders.id")),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("exchange_status", sa.String(20)),
        sa.Column("totals_pending", sa.Boolean(), nullable=False),
        sa.Column("restatement_reason", sa.String(256)),
        sa.Column("created_at", _UTC, nullable=False),
        sa.Column("updated_at", _UTC, nullable=False),
        sa.UniqueConstraint("market", "exchange_order_id"),
        sa.CheckConstraint(
            "status IN ('prepared', 'submitting', 'unknown', 'open', 'partially_filled', "
            "'filled', 'canceled', 'expired')",
            name="status",
        ),
        sa.CheckConstraint(
            "exchange_status IN ('new', 'awaiting_trigger', 'partially_filled', "
            "'filled', 'canceled', 'expired')",
            name="exchange_status",
        ),
        sa.CheckConstraint(
            "amount > 0 AND (limit_price IS NULL OR limit_price > 0) "
            "AND (trigger_price IS NULL OR trigger_price > 0)",
            name="amounts",
        ),
        sa.CheckConstraint(
            "((role = 'entry' AND side = 'buy' AND order_type = 'limit' "
            "AND time_in_force IS NOT DISTINCT FROM 'FOK' AND limit_price IS NOT NULL "
            "AND approval_hash IS NOT NULL AND entry_id IS NULL AND trigger_price IS NULL "
            "AND trigger_reference IS NULL) OR "
            "(role = 'protective_stop' AND side = 'sell' AND order_type = 'stop_loss' "
            "AND time_in_force IS NULL AND limit_price IS NULL AND approval_hash IS NULL "
            "AND entry_id IS NOT NULL AND trigger_price IS NOT NULL "
            "AND trigger_reference IS NOT NULL))",
            name="terms",
        ),
    )
    op.create_index("ix_live_orders_entry_id", "live_orders", ["entry_id"])
    op.create_table(
        "live_fills",
        sa.Column("market", sa.String(24), primary_key=True),
        sa.Column("exchange_order_id", sa.String(64), primary_key=True),
        sa.Column("fill_id", sa.String(64), primary_key=True),
        sa.Column("amount", _AMOUNT, nullable=False),
        sa.Column("price", _AMOUNT, nullable=False),
        sa.Column("taker", sa.Boolean(), nullable=False),
        sa.Column("settled", sa.Boolean(), nullable=False),
        sa.Column("fee", _AMOUNT),
        sa.Column("fee_currency", sa.String(20)),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("executed_at", _UTC, nullable=False),
        sa.ForeignKeyConstraint(
            ["market", "exchange_order_id"], ["live_orders.market", "live_orders.exchange_order_id"]
        ),
        sa.CheckConstraint(
            "amount > 0 AND price > 0 AND (fee IS NULL OR fee >= 0)", name="amounts"
        ),
        sa.CheckConstraint(
            "(settled AND fee IS NOT NULL AND fee_currency IS NOT NULL) OR "
            "(NOT settled AND fee IS NULL AND fee_currency IS NULL)",
            name="settlement",
        ),
        sa.CheckConstraint("source IN ('rest_trades', 'rest_order')", name="source"),
    )
    op.create_table(
        "live_positions",
        sa.Column("entry_id", sa.Uuid(), sa.ForeignKey("live_orders.id"), primary_key=True),
        sa.Column("net_base", sa.Numeric(), nullable=False),
        sa.Column("cost_quote", sa.Numeric(), nullable=False),
        sa.Column("protected_base", sa.Numeric(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.CheckConstraint("cost_quote >= 0 AND protected_base >= 0", name="amounts"),
        sa.CheckConstraint("status IN ('open', 'closed', 'needs_review')", name="status"),
    )
    op.create_table(
        "live_reservations",
        sa.Column("entry_id", sa.Uuid(), sa.ForeignKey("live_orders.id"), primary_key=True),
        sa.Column("maximum_quote", _AMOUNT, nullable=False),
        sa.Column("reserved_quote", sa.Numeric(), nullable=False),
        sa.Column("max_taker_fee_rate", _AMOUNT, nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.CheckConstraint(
            "maximum_quote > 0 AND reserved_quote >= 0 "
            "AND max_taker_fee_rate >= 0 AND max_taker_fee_rate < 1",
            name="amounts",
        ),
        sa.CheckConstraint("status IN ('active', 'held', 'converted', 'released')", name="status"),
    )
    op.create_table(
        "live_incidents",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("severity", sa.String(16), nullable=False),
        sa.Column("order_id", sa.Uuid(), sa.ForeignKey("live_orders.id")),
        sa.Column("fill_id", sa.String(64)),
        sa.Column("description", sa.String(256), nullable=False),
        sa.Column("opened_at", _UTC, nullable=False),
        sa.Column("resolved_at", _UTC),
        sa.Column("resolution_reason", sa.String(256)),
        sa.CheckConstraint(
            "kind IN ('unknown_submit', 'order_conflict', 'fill_conflict', 'fee_currency', "
            "'order_totals', 'entry_terms', 'position_balance', 'protection', 'allocation') "
            "AND severity = 'critical'",
            name="kind",
        ),
        sa.CheckConstraint(
            "(resolved_at IS NULL AND resolution_reason IS NULL) OR "
            "(resolved_at >= opened_at AND length(trim(resolution_reason)) > 0 "
            "AND resolved_at IS NOT NULL AND resolution_reason IS NOT NULL)",
            name="resolution",
        ),
    )


def downgrade() -> None:
    op.drop_table("live_incidents")
    op.drop_table("live_reservations")
    op.drop_table("live_positions")
    op.drop_table("live_fills")
    op.drop_table("live_orders")
    op.drop_table("live_approvals")
    op.drop_table("live_allocation_policy")
    op.drop_table("live_state")
