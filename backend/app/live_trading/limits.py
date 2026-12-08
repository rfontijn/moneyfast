"""Fixed live-execution limits (TASK-025D0, decisions B-04, B-12, B-13 and B-14).

These are code constants on purpose: no configuration, environment variable or API input
can change them. Changing one requires a code change and a review.
"""

from datetime import timedelta
from decimal import Decimal
from typing import Final

# Live order submission stays closed until 025D2 provides a reviewed exchange writer and
# the go-live conditions of TASK-025D0 are met. This flag alone never opens the gate.
LIVE_ORDER_SUBMISSION_VERIFIED: Final = False

# The total live allocation policy must be exactly this amount (B-13).
LIVE_CAP_EUR: Final = Decimal("100")

# A stop must stay above the quote minimum after a gap down of up to 50% (B-04).
STOP_NOTIONAL_MARGIN: Final = Decimal("2")

# Freshness of the risk assessment and market terms used for one submission (B-13).
RISK_MAX_AGE: Final = timedelta(seconds=5)
MARKET_TERMS_MAX_AGE: Final = timedelta(seconds=60)

# Longest validity of an operator approval, and the latest protection deadline (B-13, B-14).
APPROVAL_MAX_TTL: Final = timedelta(seconds=120)
PROTECTION_MAX_WINDOW: Final = timedelta(minutes=30)

# How long an operator may take to approve a stored live proposal (TASK-025E1). Approval
# always repeats the risk assessment with fresh inputs; this only bounds stale proposals.
PROPOSAL_MAX_AGE: Final = timedelta(minutes=2)

# Only a parsed HTTP 400 with one of these Bitvavo error codes is a definitive rejection.
# 205: invalid parameter value; 216: insufficient balance (TASK-025D0, S8 and B-12).
DEFINITIVE_REJECTION_HTTP_STATUS: Final = 400
DEFINITIVE_REJECTION_CODES: Final = frozenset({205, 216})
