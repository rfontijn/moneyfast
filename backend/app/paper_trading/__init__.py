"""Paper-only proposal transitions and pure account valuation.

This package exports only pure domain code. ``app.paper_trading.service`` adds database
persistence and is imported explicitly.
"""

from app.paper_trading.engine import approve_proposal, cancel_proposal, create_proposal
from app.paper_trading.ledger import (
    PaperAccount,
    PaperLedgerError,
    PaperPosition,
    day_start,
    portfolio_snapshot,
    position_from_proposal,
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
    "PaperLedgerError",
    "PaperPosition",
    "PaperProposal",
    "PaperProposalResult",
    "PaperProposalStatus",
    "PaperTradingPolicy",
    "SimulatedFill",
    "approve_proposal",
    "cancel_proposal",
    "create_proposal",
    "day_start",
    "portfolio_snapshot",
    "position_from_proposal",
]
