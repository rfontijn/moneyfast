"""Live execution contracts: approval binding, rejected orders and one protective stop.

TASK-025D1. Approvals gain the human approver, a numeric Bitvavo operatorId, the risk binding
and the protection terms. Existing approvals cannot be converted safely, so the upgrade stops
when any exist instead of guessing values.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | Sequence[str] | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_AMOUNT = sa.Numeric(38, 18)
_UTC = sa.DateTime(timezone=True)
_STATUSES = (
    "'prepared', 'submitting', 'unknown', 'open', 'partially_filled', 'filled', "
    "'canceled', 'expired'"
)


def _order_status_constraint() -> str:
    """The stored name of the live order status check, which depends on the naming convention.

    Callers pass it through ``op.f`` so the convention is not applied a second time.
    """
    for constraint in sa.inspect(op.get_bind()).get_check_constraints("live_orders"):
        if "'prepared'" in str(constraint["sqltext"]) and constraint["name"]:
            return str(constraint["name"])
    raise RuntimeError("live order status constraint not found")


def upgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT count(*) FROM live_approvals")):
        raise RuntimeError(
            "live_approvals is not empty: existing approvals cannot be bound to a numeric "
            "operatorId, a risk assessment or protection terms"
        )
    op.alter_column("live_approvals", "operator_id", new_column_name="approved_by")
    op.add_column("live_approvals", sa.Column("operator_id", sa.BigInteger(), nullable=False))
    op.add_column("live_approvals", sa.Column("risk_binding_hash", sa.String(64), nullable=False))
    op.add_column("live_approvals", sa.Column("risk_evaluated_at", _UTC, nullable=False))
    op.add_column("live_approvals", sa.Column("max_protect_base", _AMOUNT, nullable=False))
    op.add_column("live_approvals", sa.Column("protection_deadline", _UTC, nullable=False))
    op.create_check_constraint("operator", "live_approvals", "operator_id >= 1")
    op.create_check_constraint(
        "protection",
        "live_approvals",
        "max_protect_base > 0 AND max_protect_base <= amount "
        "AND risk_evaluated_at <= approved_at AND expires_at < protection_deadline",
    )

    op.drop_constraint(op.f(_order_status_constraint()), "live_orders", type_="check")
    op.create_check_constraint("status", "live_orders", f"status IN ({_STATUSES}, 'rejected')")
    op.add_column("live_orders", sa.Column("risk_hash", sa.String(64)))
    op.create_check_constraint("risk_hash", "live_orders", "risk_hash IS NULL OR role = 'entry'")
    op.create_index(
        "uq_live_orders_one_protective_stop",
        "live_orders",
        ["entry_id"],
        unique=True,
        postgresql_where=sa.text("role = 'protective_stop'"),
    )


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT count(*) FROM live_orders WHERE status = 'rejected'")):
        raise RuntimeError("rejected live orders cannot be represented before 0009")
    op.drop_index("uq_live_orders_one_protective_stop", table_name="live_orders")
    op.drop_constraint(op.f(_named("live_orders", "risk_hash")), "live_orders", type_="check")
    op.drop_column("live_orders", "risk_hash")
    op.drop_constraint(op.f(_order_status_constraint()), "live_orders", type_="check")
    op.create_check_constraint("status", "live_orders", f"status IN ({_STATUSES})")

    op.drop_constraint(
        op.f(_named("live_approvals", "protection")), "live_approvals", type_="check"
    )
    op.drop_constraint(op.f(_named("live_approvals", "operator")), "live_approvals", type_="check")
    for column in (
        "protection_deadline",
        "max_protect_base",
        "risk_evaluated_at",
        "risk_binding_hash",
        "operator_id",
    ):
        op.drop_column("live_approvals", column)
    op.alter_column("live_approvals", "approved_by", new_column_name="operator_id")


def _named(table: str, name: str) -> str:
    """The stored name of a check constraint created as ``name`` by this migration."""
    for constraint in sa.inspect(op.get_bind()).get_check_constraints(table):
        if constraint["name"] in {name, f"ck_{table}_{name}"}:
            return str(constraint["name"])
    raise RuntimeError(f"check constraint {name} not found on {table}")
