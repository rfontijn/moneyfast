"""close paper positions and track account activity

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-04 22:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0004"
down_revision: str | Sequence[str] | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_CLOSE_COLUMNS = (
    "close_id",
    "closed_at",
    "price_observed_at",
    "exit_price",
    "exit_fee_rate",
    "exit_notional",
    "exit_fee",
    "net_proceeds",
    "realized_pnl",
    "close_snapshot",
)


def upgrade() -> None:
    """Add close state and backfill the monotone activity watermark."""
    op.add_column(
        "paper_accounts",
        sa.Column("last_activity_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "paper_positions",
        sa.Column("status", sa.String(length=16), nullable=True),
    )
    op.add_column("paper_positions", sa.Column("close_id", sa.Uuid(), nullable=True))
    op.add_column(
        "paper_positions", sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "paper_positions",
        sa.Column("price_observed_at", sa.DateTime(timezone=True), nullable=True),
    )
    for column in (
        "exit_price",
        "exit_fee_rate",
        "exit_notional",
        "exit_fee",
        "net_proceeds",
        "realized_pnl",
    ):
        op.add_column("paper_positions", sa.Column(column, sa.Numeric(), nullable=True))
    op.add_column(
        "paper_positions",
        sa.Column(
            "close_snapshot",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
    )

    op.execute("UPDATE paper_positions SET status = 'open'")
    op.execute(
        """
        UPDATE paper_accounts AS account
        SET last_activity_at = GREATEST(
            account.opened_at,
            COALESCE(
                (SELECT MAX(proposal.updated_at)
                 FROM paper_proposals AS proposal
                 WHERE proposal.quote_asset = account.quote_asset),
                account.opened_at
            ),
            COALESCE(
                (SELECT MAX(position.filled_at)
                 FROM paper_positions AS position
                 WHERE position.quote_asset = account.quote_asset),
                account.opened_at
            )
        )
        """
    )
    op.alter_column("paper_accounts", "last_activity_at", nullable=False)
    op.alter_column("paper_positions", "status", nullable=False)

    op.create_check_constraint(
        op.f("ck_paper_accounts_activity_chronology"),
        "paper_accounts",
        "last_activity_at >= opened_at",
    )
    op.create_check_constraint(
        op.f("ck_paper_positions_known_position_status"),
        "paper_positions",
        "status IN ('open', 'closed')",
    )
    op.create_check_constraint(
        op.f("ck_paper_positions_status_fields"),
        "paper_positions",
        "(status = 'open' AND close_id IS NULL AND closed_at IS NULL "
        "AND price_observed_at IS NULL AND exit_price IS NULL "
        "AND exit_fee_rate IS NULL AND exit_notional IS NULL AND exit_fee IS NULL "
        "AND net_proceeds IS NULL AND realized_pnl IS NULL AND close_snapshot IS NULL) "
        "OR (status = 'closed' AND close_id IS NOT NULL AND closed_at IS NOT NULL "
        "AND price_observed_at IS NOT NULL AND exit_price IS NOT NULL "
        "AND exit_fee_rate IS NOT NULL AND exit_notional IS NOT NULL "
        "AND exit_fee IS NOT NULL AND net_proceeds IS NOT NULL "
        "AND realized_pnl IS NOT NULL AND close_snapshot IS NOT NULL)",
    )
    op.create_check_constraint(
        op.f("ck_paper_positions_close_chronology"),
        "paper_positions",
        "filled_at <= price_observed_at AND price_observed_at <= closed_at",
    )
    op.create_check_constraint(
        op.f("ck_paper_positions_exit_values"),
        "paper_positions",
        "exit_price > 0 AND exit_fee_rate >= 0 AND exit_fee_rate <= 1",
    )
    op.create_check_constraint(
        op.f("ck_paper_positions_exit_amounts"),
        "paper_positions",
        "exit_notional = quantity * exit_price"
        " AND exit_fee = exit_notional * exit_fee_rate"
        " AND net_proceeds = exit_notional - exit_fee"
        " AND realized_pnl = net_proceeds - total_cost",
    )
    op.create_unique_constraint("uq_paper_positions_close_id", "paper_positions", ["close_id"])
    op.create_index(
        "ix_paper_positions_close_watermark",
        "paper_positions",
        ["quote_asset", "instrument_id", "source", "price_observed_at"],
    )


def downgrade() -> None:
    """Refuse to erase close history that has already affected account cash."""
    has_closed_positions: bool = (
        op.get_bind()
        .execute(sa.text("SELECT EXISTS (SELECT 1 FROM paper_positions WHERE status = 'closed')"))
        .scalar_one()
    )
    if has_closed_positions:
        raise RuntimeError(
            "Cannot downgrade paper-position closing while closed positions exist; "
            "their cash proceeds would lose their history."
        )

    op.drop_index("ix_paper_positions_close_watermark", table_name="paper_positions")
    op.drop_constraint("uq_paper_positions_close_id", "paper_positions", type_="unique")
    for name in (
        "ck_paper_positions_exit_amounts",
        "ck_paper_positions_exit_values",
        "ck_paper_positions_close_chronology",
        "ck_paper_positions_status_fields",
        "ck_paper_positions_known_position_status",
    ):
        op.drop_constraint(op.f(name), "paper_positions", type_="check")
    op.drop_constraint(
        op.f("ck_paper_accounts_activity_chronology"), "paper_accounts", type_="check"
    )
    for column in reversed(_CLOSE_COLUMNS):
        op.drop_column("paper_positions", column)
    op.drop_column("paper_positions", "status")
    op.drop_column("paper_accounts", "last_activity_at")
