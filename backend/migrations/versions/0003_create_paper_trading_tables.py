"""create paper trading tables

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-02 10:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0003"
down_revision: str | Sequence[str] | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    # NUMERIC without precision or scale stores every exact Decimal without rounding.
    op.create_table(
        "paper_accounts",
        sa.Column("quote_asset", sa.String(length=20), nullable=False),
        sa.Column("initial_cash", sa.Numeric(), nullable=False),
        sa.Column("cash", sa.Numeric(), nullable=False),
        sa.Column("opened_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "initial_cash > 0", name=op.f("ck_paper_accounts_positive_initial_cash")
        ),
        sa.CheckConstraint("cash >= 0", name=op.f("ck_paper_accounts_non_negative_cash")),
        sa.PrimaryKeyConstraint("quote_asset", name=op.f("pk_paper_accounts")),
    )
    op.create_table(
        "paper_proposals",
        sa.Column("proposal_id", sa.Uuid(), nullable=False),
        sa.Column("quote_asset", sa.String(length=20), nullable=False),
        sa.Column("instrument_id", sa.Uuid(), nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.CheckConstraint(
            "status IN ('pending', 'filled', 'cancelled', 'rejected')",
            name=op.f("ck_paper_proposals_known_status"),
        ),
        sa.CheckConstraint(
            "updated_at >= created_at", name=op.f("ck_paper_proposals_chronological")
        ),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["instruments.id"],
            name=op.f("fk_paper_proposals_instrument_id_instruments"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["quote_asset"],
            ["paper_accounts.quote_asset"],
            name=op.f("fk_paper_proposals_quote_asset_paper_accounts"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("proposal_id", name=op.f("pk_paper_proposals")),
    )
    op.create_index(
        "ix_paper_proposals_quote_asset", "paper_proposals", ["quote_asset"], unique=False
    )
    op.create_table(
        "paper_positions",
        sa.Column("proposal_id", sa.Uuid(), nullable=False),
        sa.Column("quote_asset", sa.String(length=20), nullable=False),
        sa.Column("instrument_id", sa.Uuid(), nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("filled_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("quantity", sa.Numeric(), nullable=False),
        sa.Column("entry_price", sa.Numeric(), nullable=False),
        sa.Column("fee_rate", sa.Numeric(), nullable=False),
        sa.Column("notional", sa.Numeric(), nullable=False),
        sa.Column("fee", sa.Numeric(), nullable=False),
        sa.Column("total_cost", sa.Numeric(), nullable=False),
        sa.Column("stop_fill", sa.Numeric(), nullable=False),
        sa.Column("stop_value", sa.Numeric(), nullable=False),
        sa.CheckConstraint(
            "quantity > 0 AND entry_price > 0 AND stop_fill > 0",
            name=op.f("ck_paper_positions_positive_values"),
        ),
        sa.CheckConstraint(
            "fee_rate >= 0 AND fee_rate <= 1", name=op.f("ck_paper_positions_fee_rate_range")
        ),
        sa.CheckConstraint(
            "notional = quantity * entry_price"
            " AND fee = notional * fee_rate"
            " AND total_cost = notional + fee",
            name=op.f("ck_paper_positions_entry_amounts"),
        ),
        sa.CheckConstraint(
            "stop_value = quantity * stop_fill * (1 - fee_rate)",
            name=op.f("ck_paper_positions_stop_value"),
        ),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["instruments.id"],
            name=op.f("fk_paper_positions_instrument_id_instruments"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["proposal_id"],
            ["paper_proposals.proposal_id"],
            name=op.f("fk_paper_positions_proposal_id_paper_proposals"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["quote_asset"],
            ["paper_accounts.quote_asset"],
            name=op.f("fk_paper_positions_quote_asset_paper_accounts"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("proposal_id", name=op.f("pk_paper_positions")),
    )
    op.create_index(
        "ix_paper_positions_quote_asset", "paper_positions", ["quote_asset"], unique=False
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("ix_paper_positions_quote_asset", table_name="paper_positions")
    op.drop_table("paper_positions")
    op.drop_index("ix_paper_proposals_quote_asset", table_name="paper_proposals")
    op.drop_table("paper_proposals")
    op.drop_table("paper_accounts")
