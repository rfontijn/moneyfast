"""Database models for the isolated live ledger."""

from datetime import datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Numeric,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.database import Base


class LiveStateRecord(Base):
    __tablename__ = "live_state"
    __table_args__ = (
        CheckConstraint("id = 1", name="singleton"),
        CheckConstraint("status IN ('disabled', 'armed', 'blocked')", name="status"),
        CheckConstraint("status = 'blocked' OR cardinality(block_reasons) = 0", name="reasons"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    status: Mapped[str] = mapped_column(String(16), server_default="disabled")
    block_reasons: Mapped[list[str]] = mapped_column(ARRAY(String(32)), server_default="{}")


class LivePolicyRecord(Base):
    __tablename__ = "live_allocation_policy"
    __table_args__ = (
        CheckConstraint("id = 1", name="singleton"),
        CheckConstraint("cap_quote > 0 AND quote_asset = 'EUR'", name="cap"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    cap_quote: Mapped[Decimal]
    quote_asset: Mapped[str] = mapped_column(String(3))


class LiveApprovalRecord(Base):
    __tablename__ = "live_approvals"
    __table_args__ = (
        CheckConstraint(
            "amount > 0 AND max_total_cost > 0 AND stop_trigger > 0 "
            "AND stop_trigger < max_limit_price AND max_limit_price < take_profit",
            name="terms",
        ),
        CheckConstraint("approved_at < expires_at", name="validity"),
        CheckConstraint("operator_id >= 1", name="operator"),
        CheckConstraint(
            "max_protect_base > 0 AND max_protect_base <= amount "
            "AND risk_evaluated_at <= approved_at AND expires_at < protection_deadline",
            name="protection",
        ),
    )

    proposal_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    approved_by: Mapped[str] = mapped_column(String(64))
    operator_id: Mapped[int] = mapped_column(BigInteger)
    market: Mapped[str] = mapped_column(String(24))
    amount: Mapped[Decimal]
    max_limit_price: Mapped[Decimal]
    max_total_cost: Mapped[Decimal]
    stop_trigger: Mapped[Decimal]
    trigger_reference: Mapped[str] = mapped_column(String(16))
    take_profit: Mapped[Decimal]
    risk_binding_hash: Mapped[str] = mapped_column(String(64))
    risk_evaluated_at: Mapped[datetime]
    max_protect_base: Mapped[Decimal]
    protection_deadline: Mapped[datetime]
    expires_at: Mapped[datetime]
    approved_at: Mapped[datetime]


class LiveOrderRecord(Base):
    __tablename__ = "live_orders"
    __table_args__ = (
        UniqueConstraint("market", "exchange_order_id"),
        CheckConstraint(
            "status IN ('prepared', 'submitting', 'unknown', 'open', 'partially_filled', "
            "'filled', 'canceled', 'expired', 'rejected', 'released')",
            name="status",
        ),
        CheckConstraint(
            "exchange_status IN ('new', 'awaiting_trigger', 'partially_filled', "
            "'filled', 'canceled', 'expired')",
            name="exchange_status",
        ),
        CheckConstraint(
            "amount > 0 AND (limit_price IS NULL OR limit_price > 0) "
            "AND (trigger_price IS NULL OR trigger_price > 0)",
            name="amounts",
        ),
        CheckConstraint(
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
        CheckConstraint("risk_hash IS NULL OR role = 'entry'", name="risk_hash"),
        # At most one protective stop per entry, ever (TASK-025D0, B-14).
        Index(
            "uq_live_orders_one_protective_stop",
            "entry_id",
            unique=True,
            postgresql_where=text("role = 'protective_stop'"),
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    client_order_id: Mapped[UUID] = mapped_column(unique=True)
    market: Mapped[str] = mapped_column(String(24))
    exchange_order_id: Mapped[str | None] = mapped_column(String(64))
    role: Mapped[str] = mapped_column(String(16))
    side: Mapped[str] = mapped_column(String(4))
    order_type: Mapped[str] = mapped_column(String(16))
    time_in_force: Mapped[str | None] = mapped_column(String(3))
    amount: Mapped[Decimal]
    limit_price: Mapped[Decimal | None]
    trigger_price: Mapped[Decimal | None]
    trigger_reference: Mapped[str | None] = mapped_column(String(16))
    approval_hash: Mapped[str | None] = mapped_column(
        ForeignKey("live_approvals.proposal_hash"), unique=True
    )
    risk_hash: Mapped[str | None] = mapped_column(String(64))
    entry_id: Mapped[UUID | None] = mapped_column(ForeignKey("live_orders.id"), index=True)
    status: Mapped[str] = mapped_column(String(16))
    exchange_status: Mapped[str | None] = mapped_column(String(20))
    totals_pending: Mapped[bool]
    restatement_reason: Mapped[str | None] = mapped_column(String(256))
    created_at: Mapped[datetime]
    updated_at: Mapped[datetime]


class LiveFillRecord(Base):
    __tablename__ = "live_fills"
    __table_args__ = (
        ForeignKeyConstraint(
            ["market", "exchange_order_id"], ["live_orders.market", "live_orders.exchange_order_id"]
        ),
        CheckConstraint("amount > 0 AND price > 0 AND (fee IS NULL OR fee >= 0)", name="amounts"),
        CheckConstraint(
            "(settled AND fee IS NOT NULL AND fee_currency IS NOT NULL) OR "
            "(NOT settled AND fee IS NULL AND fee_currency IS NULL)",
            name="settlement",
        ),
        CheckConstraint("source IN ('rest_trades', 'rest_order')", name="source"),
    )

    market: Mapped[str] = mapped_column(String(24), primary_key=True)
    exchange_order_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    fill_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    amount: Mapped[Decimal]
    price: Mapped[Decimal]
    taker: Mapped[bool]
    settled: Mapped[bool]
    fee: Mapped[Decimal | None]
    fee_currency: Mapped[str | None] = mapped_column(String(20))
    source: Mapped[str] = mapped_column(String(16))
    executed_at: Mapped[datetime]


class LivePositionRecord(Base):
    __tablename__ = "live_positions"
    __table_args__ = (
        CheckConstraint("cost_quote >= 0 AND protected_base >= 0", name="amounts"),
        CheckConstraint("status IN ('open', 'closed', 'needs_review')", name="status"),
    )

    entry_id: Mapped[UUID] = mapped_column(ForeignKey("live_orders.id"), primary_key=True)
    net_base: Mapped[Decimal] = mapped_column(Numeric())
    cost_quote: Mapped[Decimal] = mapped_column(Numeric())
    protected_base: Mapped[Decimal] = mapped_column(Numeric())
    status: Mapped[str] = mapped_column(String(16))


class LiveReservationRecord(Base):
    __tablename__ = "live_reservations"
    __table_args__ = (
        CheckConstraint(
            "maximum_quote > 0 AND reserved_quote >= 0 "
            "AND max_taker_fee_rate >= 0 AND max_taker_fee_rate < 1",
            name="amounts",
        ),
        CheckConstraint("status IN ('active', 'held', 'converted', 'released')", name="status"),
    )

    entry_id: Mapped[UUID] = mapped_column(ForeignKey("live_orders.id"), primary_key=True)
    maximum_quote: Mapped[Decimal]
    reserved_quote: Mapped[Decimal] = mapped_column(Numeric())
    max_taker_fee_rate: Mapped[Decimal]
    status: Mapped[str] = mapped_column(String(16))


class LiveIncidentRecord(Base):
    __tablename__ = "live_incidents"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('unknown_submit', 'order_conflict', 'fill_conflict', 'fee_currency', "
            "'order_totals', 'entry_terms', 'position_balance', 'protection', 'allocation') "
            "AND severity = 'critical'",
            name="kind",
        ),
        CheckConstraint(
            "(resolved_at IS NULL AND resolution_reason IS NULL) OR "
            "(resolved_at >= opened_at AND length(trim(resolution_reason)) > 0 "
            "AND resolved_at IS NOT NULL AND resolution_reason IS NOT NULL)",
            name="resolution",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(32))
    severity: Mapped[str] = mapped_column(String(16))
    order_id: Mapped[UUID | None] = mapped_column(ForeignKey("live_orders.id"))
    fill_id: Mapped[str | None] = mapped_column(String(64))
    description: Mapped[str] = mapped_column(String(256))
    opened_at: Mapped[datetime]
    resolved_at: Mapped[datetime | None]
    resolution_reason: Mapped[str | None] = mapped_column(String(256))


class LiveProposalRecord(Base):
    """A proposal for one live entry; at most one per stored signal (TASK-025E1)."""

    __tablename__ = "live_proposals"
    __table_args__ = (
        UniqueConstraint(
            "instrument_id",
            "source",
            "timeframe",
            "candle_open_time",
            "strategy_id",
            "strategy_version",
        ),
        CheckConstraint(
            "amount > 0 AND limit_price > 0 AND max_total_cost > 0 AND stop_trigger > 0 "
            "AND stop_trigger < limit_price AND limit_price < take_profit "
            "AND max_taker_fee_rate >= 0 AND max_taker_fee_rate < 1",
            name="terms",
        ),
        CheckConstraint(
            "risk_evaluated_at <= created_at AND created_at < expires_at "
            "AND created_at <= updated_at",
            name="times",
        ),
        CheckConstraint(
            "(status IN ('pending', 'cancelled') AND entry_id IS NULL) OR "
            "(status = 'approved' AND entry_id IS NOT NULL)",
            name="status",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    proposal_hash: Mapped[str] = mapped_column(String(64), unique=True)
    instrument_id: Mapped[UUID]
    source: Mapped[str] = mapped_column(String(32))
    timeframe: Mapped[str] = mapped_column(String(8))
    candle_open_time: Mapped[datetime]
    strategy_id: Mapped[str] = mapped_column(String(64))
    strategy_version: Mapped[str] = mapped_column(String(32))
    market: Mapped[str] = mapped_column(String(24))
    amount: Mapped[Decimal]
    limit_price: Mapped[Decimal]
    max_total_cost: Mapped[Decimal]
    stop_trigger: Mapped[Decimal]
    trigger_reference: Mapped[str] = mapped_column(String(16))
    take_profit: Mapped[Decimal]
    max_taker_fee_rate: Mapped[Decimal]
    risk_binding_hash: Mapped[str] = mapped_column(String(64))
    risk_evaluated_at: Mapped[datetime]
    assessment: Mapped[dict[str, object]] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(String(16))
    entry_id: Mapped[UUID | None] = mapped_column(ForeignKey("live_orders.id"), unique=True)
    created_at: Mapped[datetime]
    expires_at: Mapped[datetime]
    updated_at: Mapped[datetime]
