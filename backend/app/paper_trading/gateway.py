"""Server-owned input assembly; only PaperTradingService mutates paper state."""

import asyncio
from uuid import UUID

from pydantic import TypeAdapter

from app.domain.market import FeeRateOrigin, MarketType
from app.domain.market.values import UtcDatetime
from app.market_data.trading_rules import TradingRulesProvider, TradingRulesUnavailableError
from app.paper_trading.inputs import (
    AccountFeesProvider,
    PaperInputStore,
    PaperInputsUnavailableError,
    QuoteProvider,
    ServerClock,
    SignalKey,
)
from app.paper_trading.models import PaperProposal, PaperProposalStatus, PaperTradingPolicy
from app.paper_trading.service import (
    PaperConflictError,
    PaperCreationResult,
    PaperMarketSnapshot,
    PaperProposalNotFoundError,
    PaperTradingService,
)
from app.risk import RiskLimits
from app.signals.models import Signal

_UTC = TypeAdapter(UtcDatetime)


class StoredSignalNotFoundError(Exception):
    pass


class PaperGateway:
    def __init__(
        self,
        *,
        service: PaperTradingService,
        store: PaperInputStore,
        quotes: QuoteProvider,
        fees: AccountFeesProvider,
        rules: TradingRulesProvider,
        source: str,
        limits: RiskLimits,
        policy: PaperTradingPolicy,
        timeout_seconds: float,
        clock: ServerClock,
    ) -> None:
        self.service = service
        self._store = store
        self._quotes = quotes
        self._fees = fees
        self._rules = rules
        self._source = source
        self._limits = limits
        self._policy = policy
        self._timeout = timeout_seconds
        self._clock = clock

    async def create(self, proposal_id: UUID, key: SignalKey) -> PaperCreationResult:
        existing = await self.service.get_proposal(proposal_id)
        if existing is not None:
            return self._retry(existing, key)
        signal = await self._store.get_signal(key)
        if signal is None:
            raise StoredSignalNotFoundError
        if SignalKey.of(signal) != key:
            raise PaperInputsUnavailableError("stored_signal_binding")
        market = await self._market(signal)
        try:
            return await self.service.create_proposal(
                proposal_id, market, self._limits, self._policy
            )
        except PaperConflictError:
            existing = await self.service.get_proposal(proposal_id)
            if existing is None:
                raise
            return self._retry(existing, key)

    @staticmethod
    def _retry(proposal: PaperProposal, key: SignalKey) -> PaperCreationResult:
        if SignalKey.of(proposal.initial_input.signal) != key:
            raise PaperConflictError("proposal id belongs to a different signal key")
        return PaperCreationResult(proposal=proposal, reasons=(), created=False)

    async def get(self, proposal_id: UUID) -> PaperProposal:
        proposal = await self.service.get_proposal(proposal_id)
        if proposal is None:
            raise PaperProposalNotFoundError
        return proposal

    async def approve(self, proposal_id: UUID) -> PaperProposal:
        proposal = await self.get(proposal_id)
        if proposal.status is not PaperProposalStatus.PENDING:
            return proposal
        market = await self._market(proposal.initial_input.signal)
        if market.instrument != proposal.initial_input.instrument:
            raise PaperInputsUnavailableError("instrument_changed")
        return await self.service.approve_proposal(proposal_id, market)

    async def cancel(self, proposal_id: UUID) -> PaperProposal:
        proposal = await self.get(proposal_id)
        if proposal.status is not PaperProposalStatus.PENDING:
            return proposal
        return await self.service.cancel_proposal(
            proposal_id, _UTC.validate_python(self._clock(), strict=True)
        )

    async def _market(self, signal: Signal) -> PaperMarketSnapshot:
        return await observe_market(
            signal,
            store=self._store,
            quotes=self._quotes,
            fees=self._fees,
            rules=self._rules,
            source=self._source,
            timeout_seconds=self._timeout,
            clock=self._clock,
        )


async def observe_market(
    signal: Signal,
    *,
    store: PaperInputStore,
    quotes: QuoteProvider,
    fees: AccountFeesProvider,
    rules: TradingRulesProvider,
    source: str,
    timeout_seconds: float,
    clock: ServerClock,
) -> PaperMarketSnapshot:
    """Read one bound, current market snapshot for ``signal``; raise when untrustworthy.

    Shared by the paper and live gateways (TASK-025E1). It only reads.
    """
    if signal.source != source or rules.source != signal.source:
        raise PaperInputsUnavailableError("source_unavailable")
    instrument = await store.get_instrument(signal.instrument_id)
    mapping = await store.get_mapping(signal.instrument_id, signal.source)
    if (
        instrument is None
        or mapping is None
        or instrument.id != signal.instrument_id
        or mapping.instrument_id != signal.instrument_id
        or mapping.source != signal.source
        or instrument.market_type is not MarketType.CRYPTO_SPOT
    ):
        raise PaperInputsUnavailableError("market_binding")
    try:
        async with asyncio.timeout(timeout_seconds):
            ticker = await quotes.get_quote(instrument, mapping)
            trading_rules = await rules.get_trading_rules(instrument.id)
            account_fees = await fees.get_account_fees(mapping, instrument.quote_asset)
    except TimeoutError:
        raise PaperInputsUnavailableError("provider_timeout") from None
    except TradingRulesUnavailableError:
        raise PaperInputsUnavailableError("rules_unavailable") from None
    # A mapping modified while providers were running must not silently change markets.
    if await store.get_mapping(instrument.id, signal.source) != mapping:
        raise PaperInputsUnavailableError("mapping_changed")
    if (
        ticker.instrument_id != instrument.id
        or ticker.source != signal.source
        or trading_rules.instrument_id != instrument.id
        or trading_rules.source != signal.source
        or account_fees.mapping != mapping
        or account_fees.rates.source != signal.source
        or account_fees.rates.origin is not FeeRateOrigin.ACCOUNT
        or account_fees.rates.taker_fee_rate is None
        or ticker.best_bid is None
        or ticker.best_ask is None
    ):
        raise PaperInputsUnavailableError("snapshot_binding")
    return PaperMarketSnapshot(
        signal=signal,
        instrument=instrument,
        ticker=ticker,
        trading_rules=trading_rules,
        fee_rates=account_fees.rates,
        evaluated_at=_UTC.validate_python(clock(), strict=True),
    )
