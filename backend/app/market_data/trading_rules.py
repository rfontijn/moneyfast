from typing import Protocol

from app.domain.market import InstrumentId, TradingRules


class TradingRulesUnavailableError(Exception):
    """The provider could not supply trading rules for the instrument."""


class TradingRulesProvider(Protocol):
    """A source of trading-rule snapshots per instrument.

    Implementations normalize provider payloads into ``TradingRules`` and set every
    rule they cannot establish to ``None``; they never invent default values. Callers
    must check that the returned ``instrument_id`` and ``source`` match the request.
    """

    @property
    def source(self) -> str: ...

    async def get_trading_rules(self, instrument_id: InstrumentId) -> TradingRules:
        """Return the current rules, or raise ``TradingRulesUnavailableError``."""
