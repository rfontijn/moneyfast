"""Paper-only proposal transitions and pure account valuation.

This package exports only pure domain code. ``app.paper_trading.service`` adds database
persistence and is imported explicitly.
"""

from app.paper_trading.closing import (
    PaperCloseOutcome,
    PaperClosePolicy,
    PaperCloseRequest,
    PaperPositionStatus,
    close_position,
)
from app.paper_trading.engine import approve_proposal, cancel_proposal, create_proposal
from app.paper_trading.ledger import (
    PaperAccount,
    PaperAccountSummary,
    PaperLedgerError,
    PaperPosition,
    account_summary,
    day_start,
    portfolio_snapshot,
    position_from_proposal,
    validate_cash_invariant,
)
from app.paper_trading.models import (
    PaperProposal,
    PaperProposalResult,
    PaperProposalStatus,
    PaperTradingPolicy,
    SimulatedFill,
)

__all__ = [
    "PaperAccount",
    "PaperAccountSummary",
    "PaperCloseOutcome",
    "PaperClosePolicy",
    "PaperCloseRequest",
    "PaperLedgerError",
    "PaperPosition",
    "PaperPositionStatus",
    "PaperProposal",
    "PaperProposalResult",
    "PaperProposalStatus",
    "PaperTradingPolicy",
    "SimulatedFill",
    "approve_proposal",
    "account_summary",
    "cancel_proposal",
    "close_position",
    "create_proposal",
    "day_start",
    "portfolio_snapshot",
    "position_from_proposal",
    "validate_cash_invariant",
]
