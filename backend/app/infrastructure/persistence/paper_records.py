"""Paper-trading tables. Domain validation lives in ``app.paper_trading``.

Amounts use NUMERIC without precision or scale, so PostgreSQL stores every exact Decimal
without rounding.
"""

from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import CheckConstraint, ForeignKey, Index, Numeric, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.database import Base

PAPER_PROPOSAL_ACCOUNT_INDEX = "ix_paper_proposals_quote_asset"
PAPER_POSITION_ACCOUNT_INDEX = "ix_paper_positions_quote_asset"


def exact_amount() -> Mapped[Decimal]:
    return mapped_column(Numeric(asdecimal=True))


class PaperAccountRecord(Base):
    """One paper account per quote currency; not an exchange balance."""

    __tablename__ = "paper_accounts"
    __table_args__ = (
        CheckConstraint("initial_cash > 0", name="positive_initial_cash"),
        CheckConstraint("cash >= 0", name="non_negative_cash"),
    )

    quote_asset: Mapped[str] = mapped_column(String(20), primary_key=True)
    initial_cash: Mapped[Decimal] = exact_amount()
    cash: Mapped[Decimal] = exact_amount()
    opened_at: Mapped[datetime]


class PaperProposalRecord(Base):
    """Latest state of a paper proposal; ``snapshot`` holds the full validated domain value."""

    __tablename__ = "paper_proposals"
    __table_args__ = (
        Index(PAPER_PROPOSAL_ACCOUNT_INDEX, "quote_asset"),
        CheckConstraint(
            "status IN ('pending', 'filled', 'cancelled', 'rejected')", name="known_status"
        ),
        CheckConstraint("updated_at >= created_at", name="chronological"),
    )

    proposal_id: Mapped[UUID] = mapped_column(primary_key=True)
    quote_asset: Mapped[str] = mapped_column(
        String(20), ForeignKey("paper_accounts.quote_asset", ondelete="RESTRICT")
    )
    instrument_id: Mapped[UUID] = mapped_column(ForeignKey("instruments.id", ondelete="RESTRICT"))
    source: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[datetime]
    updated_at: Mapped[datetime]
    # Decimals are stored as JSON strings, never as floats.
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB)


class PaperPositionRecord(Base):
    """An open paper position created by exactly one filled proposal."""

    __tablename__ = "paper_positions"
    __table_args__ = (
        Index(PAPER_POSITION_ACCOUNT_INDEX, "quote_asset"),
        CheckConstraint(
            "quantity > 0 AND entry_price > 0 AND stop_fill > 0", name="positive_values"
        ),
        CheckConstraint("fee_rate >= 0 AND fee_rate <= 1", name="fee_rate_range"),
        # PostgreSQL NUMERIC arithmetic is exact, so these hold without tolerance.
        CheckConstraint(
            "notional = quantity * entry_price"
            " AND fee = notional * fee_rate"
            " AND total_cost = notional + fee",
            name="entry_amounts",
        ),
        CheckConstraint("stop_value = quantity * stop_fill * (1 - fee_rate)", name="stop_value"),
    )

    proposal_id: Mapped[UUID] = mapped_column(
        ForeignKey("paper_proposals.proposal_id", ondelete="RESTRICT"), primary_key=True
    )
    quote_asset: Mapped[str] = mapped_column(
        String(20), ForeignKey("paper_accounts.quote_asset", ondelete="RESTRICT")
    )
    instrument_id: Mapped[UUID] = mapped_column(ForeignKey("instruments.id", ondelete="RESTRICT"))
    source: Mapped[str] = mapped_column(String(32))
    filled_at: Mapped[datetime]
    quantity: Mapped[Decimal] = exact_amount()
    entry_price: Mapped[Decimal] = exact_amount()
    fee_rate: Mapped[Decimal] = exact_amount()
    notional: Mapped[Decimal] = exact_amount()
    fee: Mapped[Decimal] = exact_amount()
    total_cost: Mapped[Decimal] = exact_amount()
    stop_fill: Mapped[Decimal] = exact_amount()
    stop_value: Mapped[Decimal] = exact_amount()
