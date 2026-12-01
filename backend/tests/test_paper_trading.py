"""Offline paper transitions with explicit approval and immutable snapshots."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from decimal import ROUND_UP, Decimal, Inexact, localcontext
from typing import Any, TypeVar
from uuid import UUID

import pytest
from pydantic import ValidationError

from app.domain.market import (
    FeeRateOrigin,
    FeeRates,
    Instrument,
    InstrumentId,
    MarketStatus,
    MarketType,
    Ticker,
    TimeFrame,
    TradingRules,
)
from app.domain.market.values import DomainModel
from app.paper_trading import (
    PaperProposal,
    PaperProposalResult,
    PaperProposalStatus,
    PaperTradingPolicy,
    SimulatedFill,
    approve_proposal,
    cancel_proposal,
    create_proposal,
)
from app.paper_trading.calculations import entry_amounts
from app.risk import PortfolioRiskSnapshot, RiskAssessmentInput, RiskLimits
from app.signals.models import SUPPORTING_INDICATORS, ScoreComponents, Signal, SignalConfig
from app.strategies import EmaTrendRsiConfig, StrategyDirection

D = Decimal
T0 = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
BTC = InstrumentId(UUID("00000000-0000-4000-8000-000000000001"))
PROPOSAL_ID = UUID("00000000-0000-4000-8000-000000000002")
OTHER_ID = UUID("00000000-0000-4000-8000-000000000003")
Model = TypeVar("Model", bound=DomainModel)


def revised(model: Model, **changes: Any) -> Model:
    values = {name: getattr(model, name) for name in type(model).model_fields}
    return type(model).model_validate(values | changes)


def make_limits() -> RiskLimits:
    return RiskLimits(
        max_risk_per_trade_fraction=D("0.01"),
        max_daily_loss_fraction=D("0.05"),
        max_instrument_exposure_fraction=D("0.5"),
        min_reward_risk_ratio=D("2"),
        max_spread_fraction=D("0.02"),
        max_slippage_fraction=D("0"),
        max_entry_deviation_fraction=D("0.02"),
        max_open_positions=5,
        max_quote_age_seconds=60,
        max_rules_age_seconds=60,
        max_fee_age_seconds=60,
    )


def make_policy(**changes: Any) -> PaperTradingPolicy:
    values = {"max_signal_age_seconds": 120, "max_proposal_age_seconds": 60}
    return PaperTradingPolicy(**(values | changes))


def make_input() -> RiskAssessmentInput:
    return RiskAssessmentInput(
        signal=Signal(
            instrument_id=BTC,
            source="bitvavo",
            timeframe=TimeFrame.M1,
            candle_open_time=T0 - timedelta(minutes=1),
            candle_close_time=T0,
            signal_time=T0,
            direction=StrategyDirection.LONG,
            strategy_id="ema_trend_rsi",
            strategy_version="1.0.0",
            strategy_config=EmaTrendRsiConfig(),
            reference_entry_price=D("99"),
            stop_loss=D("90"),
            take_profit=D("123"),
            risk_per_unit=D("9"),
            technical_score=D("80"),
            score_components=ScoreComponents(trend=D("1"), volume=D("1"), rsi=D("0.4")),
            supporting_indicators=tuple((name, D("1")) for name in SUPPORTING_INDICATORS),
            signal_config=SignalConfig(),
            explanation="Synthetic LONG reference levels, not execution prices.",
        ),
        instrument=Instrument(
            id=BTC,
            symbol="BTC-EUR",
            base_asset="BTC",
            quote_asset="EUR",
            market_type=MarketType.CRYPTO_SPOT,
        ),
        ticker=Ticker(
            instrument_id=BTC,
            source="bitvavo",
            timestamp=T0,
            last_price=D("99"),
            best_bid=D("99"),
            best_ask=D("99"),
            volume_24h=D("1"),
        ),
        trading_rules=TradingRules(
            instrument_id=BTC,
            source="bitvavo",
            observed_at=T0,
            market_status=MarketStatus.OPEN,
            price_step=D("0.05"),
            quantity_step=D("0.001"),
            minimum_base_quantity=D("0.001"),
            minimum_quote_notional=D("5"),
        ),
        fee_rates=FeeRates(
            source="bitvavo",
            observed_at=T0,
            origin=FeeRateOrigin.ACCOUNT,
            maker_fee_rate=None,
            taker_fee_rate=D("0.01"),
        ),
        portfolio=PortfolioRiskSnapshot(
            quote_asset="EUR",
            equity=D("10000"),
            day_start_equity=D("10000"),
            available_quote_balance=D("10000"),
            daily_loss=D("0"),
            open_positions=0,
            instrument_exposure=D("0"),
        ),
        evaluated_at=T0,
    )


def at(data: RiskAssessmentInput, time: datetime) -> RiskAssessmentInput:
    return revised(
        data,
        evaluated_at=time,
        ticker=revised(data.ticker, timestamp=time),
        trading_rules=revised(data.trading_rules, observed_at=time),
        fee_rates=revised(data.fee_rates, observed_at=time),
    )


def pending(
    data: RiskAssessmentInput | None = None,
    *,
    policy: PaperTradingPolicy | None = None,
    limits: RiskLimits | None = None,
) -> PaperProposal:
    result = create_proposal(
        PROPOSAL_ID,
        data if data is not None else make_input(),
        limits if limits is not None else make_limits(),
        policy if policy is not None else make_policy(),
    )
    assert result.proposal is not None, result.reasons
    return result.proposal


def assert_rejected(proposal: PaperProposal, reason: str) -> None:
    assert proposal.status is PaperProposalStatus.REJECTED
    assert proposal.reasons == (reason,)
    assert proposal.fill is None


def test_only_explicit_approval_generates_an_exact_simulated_entry() -> None:
    data = make_input()
    proposal = pending(data)
    assert proposal.status is PaperProposalStatus.PENDING
    assert proposal.fill is None
    refreshed = at(data, T0 + timedelta(seconds=1))
    filled = approve_proposal(proposal, PROPOSAL_ID, refreshed)

    assert filled.status is PaperProposalStatus.FILLED
    assert filled.reasons == ()
    assert filled.approval_input == refreshed
    assert filled.fill == SimulatedFill(
        proposal_id=PROPOSAL_ID,
        instrument_id=BTC,
        source="bitvavo",
        quote_asset="EUR",
        filled_at=refreshed.evaluated_at,
        quantity=D("9.182"),
        price=D("99"),
        fee_rate=D("0.01"),
        notional=D("909.018"),
        fee=D("9.09018"),
        total_cost=D("918.10818"),
    )
    assert proposal == pending(data)
    assert proposal.fill is None
    assert refreshed.portfolio == data.portfolio
    assert filled.assessment == proposal.assessment


def test_simulated_price_uses_risk_slippage_and_fee_is_charged_once() -> None:
    data = make_input()
    data = revised(
        data,
        signal=revised(
            data.signal,
            reference_entry_price=D("100"),
            risk_per_unit=D("10"),
            take_profit=D("130"),
        ),
        ticker=revised(data.ticker, best_bid=D("99"), best_ask=D("101")),
    )
    limits = revised(make_limits(), max_slippage_fraction=D("0.01"), min_reward_risk_ratio=D("1"))
    proposal = pending(data, limits=limits)
    filled = approve_proposal(proposal, PROPOSAL_ID, data)
    assert filled.fill is not None
    assert filled.fill.price == D("102.01")
    assert filled.fill.quantity == D("6.368")
    assert filled.fill.notional == D("649.59968")
    assert filled.fill.fee == D("6.4959968")
    assert filled.fill.total_cost == D("656.0956768")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("taker_fee_rate", None),
        ("origin", FeeRateOrigin.ESTIMATE),
        ("origin", FeeRateOrigin.PUBLISHED_SCHEDULE),
    ],
)
def test_unknown_or_non_account_fee_never_produces_a_proposal(field: str, value: Any) -> None:
    data = make_input()
    data = revised(data, fee_rates=revised(data.fee_rates, **{field: value}))
    result = create_proposal(PROPOSAL_ID, data, make_limits(), make_policy())
    assert result.proposal is None
    assert result.reasons == (
        "taker_fee_missing" if field == "taker_fee_rate" else "fee_origin_not_account",
    )


def test_known_zero_fee_is_not_replaced_by_maker_fee() -> None:
    data = make_input()
    data = revised(data, fee_rates=revised(data.fee_rates, taker_fee_rate=D("0")))
    proposal = pending(data)
    refreshed = revised(data, fee_rates=revised(data.fee_rates, maker_fee_rate=D("0.5")))
    result = approve_proposal(proposal, PROPOSAL_ID, refreshed)
    assert result.fill is not None
    assert result.fill.fee == D("0")
    assert result.fill.total_cost == result.fill.notional


@pytest.mark.parametrize("when", ["create", "approve"])
@pytest.mark.parametrize(
    ("part", "changes", "reason"),
    [
        ("ticker", {"best_bid": None}, "quotes_missing"),
        ("trading_rules", {"market_status": MarketStatus.CLOSED}, "market_not_open"),
        ("trading_rules", {"price_step": None}, "rule_missing:price_step"),
        ("fee_rates", {"taker_fee_rate": None}, "taker_fee_missing"),
        ("portfolio", {"open_positions": 5}, "max_open_positions"),
        ("portfolio", {"daily_loss": D("500")}, "daily_loss_limit"),
        ("portfolio", {"available_quote_balance": D("0")}, "quote_balance_unavailable"),
    ],
)
def test_risk_is_run_at_creation_and_again_at_approval(
    when: str, part: str, changes: dict[str, Any], reason: str
) -> None:
    data = make_input()
    changed = revised(data, **{part: revised(getattr(data, part), **changes)})
    if when == "create":
        result = create_proposal(PROPOSAL_ID, changed, make_limits(), make_policy())
        assert result.proposal is None
        assert result.reasons == (reason,)
    else:
        assert_rejected(approve_proposal(pending(data), PROPOSAL_ID, changed), reason)


@pytest.mark.parametrize(
    ("part", "changes"),
    [
        ("ticker", {"best_bid": D("98.9"), "best_ask": D("98.9")}),
        ("portfolio", {"equity": D("9000")}),
        ("fee_rates", {"taker_fee_rate": D("0.009")}),
        ("trading_rules", {"price_step": D("0.01")}),
        ("trading_rules", {"quantity_step": D("0.0005")}),
        ("trading_rules", {"minimum_base_quantity": D("0.002")}),
        ("trading_rules", {"minimum_quote_notional": D("6")}),
    ],
)
def test_changed_terms_need_a_new_proposal(part: str, changes: dict[str, Any]) -> None:
    data = make_input()
    proposal = pending(data)
    changed = revised(data, **{part: revised(getattr(data, part), **changes)})
    result = approve_proposal(proposal, PROPOSAL_ID, changed)
    assert_rejected(result, "financial_terms_changed")
    assert result.assessment == proposal.assessment
    with pytest.raises(ValueError, match="pending"):
        approve_proposal(result, PROPOSAL_ID, data)


@pytest.mark.parametrize("when", ["create", "approve"])
@pytest.mark.parametrize(
    ("age", "accepted"),
    [(timedelta(seconds=60), True), (timedelta(seconds=60, microseconds=1), False)],
)
def test_signal_age_boundary_is_exact_at_both_transitions(
    when: str, age: timedelta, accepted: bool
) -> None:
    data = make_input()
    policy = make_policy(max_signal_age_seconds=60, max_proposal_age_seconds=120)
    refreshed = at(data, T0 + age)
    if when == "create":
        result = create_proposal(PROPOSAL_ID, refreshed, make_limits(), policy)
        assert (result.proposal is not None) is accepted
        assert result.reasons == (() if accepted else ("data_stale:signal",))
    else:
        approved = approve_proposal(pending(data, policy=policy), PROPOSAL_ID, refreshed)
        if accepted:
            assert approved.fill is not None
        else:
            assert_rejected(approved, "data_stale:signal")


def test_future_signal_does_not_create_a_proposal() -> None:
    data = at(make_input(), T0 - timedelta(microseconds=1))
    result = create_proposal(PROPOSAL_ID, data, make_limits(), make_policy())
    assert result.proposal is None
    assert result.reasons == ("timestamp_future:signal",)


@pytest.mark.parametrize(
    ("age", "accepted"),
    [(timedelta(seconds=60), True), (timedelta(seconds=60, microseconds=1), False)],
)
def test_proposal_expiry_boundary_is_exact(age: timedelta, accepted: bool) -> None:
    data = make_input()
    result = approve_proposal(pending(data), PROPOSAL_ID, at(data, T0 + age))
    if accepted:
        assert result.fill is not None
    else:
        assert_rejected(result, "data_stale:proposal")


@pytest.mark.parametrize("part", ["ticker", "trading_rules", "fee_rates"])
@pytest.mark.parametrize("future", [False, True])
def test_stale_and_future_market_snapshots_never_fill(part: str, future: bool) -> None:
    data = make_input()
    time = T0 + (timedelta(microseconds=1) if future else -timedelta(seconds=61))
    field = "timestamp" if part == "ticker" else "observed_at"
    changed = revised(data, **{part: revised(getattr(data, part), **{field: time})})
    name = {"ticker": "ticker", "trading_rules": "rules", "fee_rates": "fees"}[part]
    reason = f"{'timestamp_future' if future else 'data_stale'}:{name}"
    assert_rejected(approve_proposal(pending(data), PROPOSAL_ID, changed), reason)


@pytest.mark.parametrize("when", ["create", "approve"])
def test_rounded_stop_must_be_strictly_below_current_bid(when: str) -> None:
    data = make_input()
    data = revised(
        data,
        signal=revised(data.signal, stop_loss=D("98.99"), take_profit=D("130")),
        fee_rates=revised(data.fee_rates, taker_fee_rate=D("0")),
    )
    # The signal stop rounds to 98.95; the risk engine compares it to the ask.
    changed = revised(data, ticker=revised(data.ticker, best_bid=D("98.95")))
    if when == "create":
        result = create_proposal(PROPOSAL_ID, changed, make_limits(), make_policy())
        assert result.proposal is None
        assert result.reasons == ("price_levels_not_around_bid",)
    else:
        rejected = approve_proposal(pending(data), PROPOSAL_ID, changed)
        assert_rejected(rejected, "price_levels_not_around_bid")


def test_target_at_bid_never_fills() -> None:
    data = make_input()
    changed = revised(data, ticker=revised(data.ticker, best_bid=D("123"), best_ask=D("123")))
    result = approve_proposal(pending(data), PROPOSAL_ID, changed)
    assert result.status is PaperProposalStatus.REJECTED
    assert result.fill is None


def test_cancellation_has_no_fill_and_cannot_be_approved() -> None:
    proposal = pending()
    offset_time = (T0 + timedelta(seconds=1)).astimezone(timezone(timedelta(hours=2)))
    cancelled = cancel_proposal(proposal, PROPOSAL_ID, offset_time)
    assert cancelled.status is PaperProposalStatus.CANCELLED
    assert cancelled.updated_at == T0 + timedelta(seconds=1)
    assert cancelled.updated_at.tzinfo is UTC
    assert cancelled.fill is None
    with pytest.raises(ValueError, match="pending"):
        approve_proposal(cancelled, PROPOSAL_ID, make_input())
    with pytest.raises(ValueError, match="pending"):
        cancel_proposal(cancelled, PROPOSAL_ID, offset_time)


def test_filled_state_cannot_generate_another_fill_or_be_cancelled() -> None:
    data = make_input()
    filled = approve_proposal(pending(data), PROPOSAL_ID, data)
    with pytest.raises(ValueError, match="pending"):
        approve_proposal(filled, PROPOSAL_ID, data)
    with pytest.raises(ValueError, match="pending"):
        cancel_proposal(filled, PROPOSAL_ID, T0)


def test_wrong_id_and_backdated_transitions_raise_without_changing_proposal() -> None:
    data = make_input()
    proposal = pending(data)
    transitions: tuple[Callable[[], object], ...] = (
        lambda: approve_proposal(proposal, OTHER_ID, data),
        lambda: cancel_proposal(proposal, OTHER_ID, T0),
        lambda: approve_proposal(proposal, PROPOSAL_ID, at(data, T0 - timedelta(seconds=1))),
        lambda: cancel_proposal(proposal, PROPOSAL_ID, T0 - timedelta(seconds=1)),
    )
    for transition in transitions:
        with pytest.raises(ValueError):
            transition()
    assert proposal.status is PaperProposalStatus.PENDING
    assert proposal.fill is None


@pytest.mark.parametrize("part", ["signal", "instrument"])
def test_approval_cannot_replace_the_original_signal_or_instrument(part: str) -> None:
    data = make_input()
    change = {"explanation": "Other signal"} if part == "signal" else {"symbol": "OTHER-EUR"}
    changed = revised(data, **{part: revised(getattr(data, part), **change)})
    with pytest.raises(ValueError, match=f"original {part}"):
        approve_proposal(pending(data), PROPOSAL_ID, changed)


@pytest.mark.parametrize("field", ["max_signal_age_seconds", "max_proposal_age_seconds"])
@pytest.mark.parametrize("value", [0, -1, True, 1.5, "60"])
def test_policy_requires_positive_strict_seconds(field: str, value: Any) -> None:
    with pytest.raises(ValidationError):
        make_policy(**{field: value})


def test_no_default_policy_naive_times_or_mutable_proposals() -> None:
    with pytest.raises(ValidationError):
        PaperTradingPolicy.model_validate({})
    proposal = pending()
    with pytest.raises(ValidationError):
        cancel_proposal(proposal, PROPOSAL_ID, T0.replace(tzinfo=None))
    with pytest.raises(ValidationError):
        revised(make_input(), evaluated_at=T0.replace(tzinfo=None))
    with pytest.raises(ValidationError):
        proposal.status = PaperProposalStatus.FILLED  # type: ignore[misc]


@pytest.mark.parametrize("value", [1.0, D("NaN"), D("Infinity")])
def test_fill_rejects_non_decimal_or_non_finite_money(value: Any) -> None:
    data = make_input()
    fill = approve_proposal(pending(data), PROPOSAL_ID, data).fill
    assert fill is not None
    with pytest.raises(ValidationError):
        revised(fill, price=value)


def test_fill_and_state_invariants_reject_inconsistent_values() -> None:
    data = make_input()
    proposal = pending(data)
    filled = approve_proposal(proposal, PROPOSAL_ID, data)
    assert filled.fill is not None
    for changes in ({"fee": D("0")}, {"total_cost": D("1")}, {"mode": "live"}):
        with pytest.raises(ValidationError):
            revised(filled.fill, **changes)
    with pytest.raises(ValidationError):
        revised(proposal, fill=filled.fill)
    with pytest.raises(ValidationError):
        revised(filled, fill=None)
    with pytest.raises(ValidationError):
        revised(filled, reasons=("failed",))
    with pytest.raises(ValidationError):
        revised(filled, fill=revised(filled.fill, proposal_id=OTHER_ID))
    with pytest.raises(ValidationError):
        PaperProposalResult(proposal=None, reasons=())


def test_decimal_context_does_not_change_results_or_leak_flags() -> None:
    data = make_input()
    proposal = pending(data)
    expected = approve_proposal(proposal, PROPOSAL_ID, data)
    with localcontext() as context:
        context.prec = 3
        context.rounding = ROUND_UP
        context.traps[Inexact] = True
        context.clear_flags()
        flags = context.flags.copy()
        assert pending(data) == proposal
        assert approve_proposal(proposal, PROPOSAL_ID, data) == expected
        assert context.flags == flags


def test_entry_accounting_refuses_an_inexact_product() -> None:
    with pytest.raises(Inexact):
        entry_amounts(D("9" * 300), D("9" * 300), D("0"))


def test_arithmetic_failure_rejects_without_a_fill(monkeypatch: pytest.MonkeyPatch) -> None:
    data = make_input()
    proposal = pending(data)

    def unsupported(*args: Decimal) -> tuple[Decimal, Decimal, Decimal]:
        raise Inexact

    monkeypatch.setattr("app.paper_trading.engine.entry_amounts", unsupported)
    assert_rejected(approve_proposal(proposal, PROPOSAL_ID, data), "arithmetic_not_supported")


def test_unexpected_error_is_not_converted_to_a_fill(monkeypatch: pytest.MonkeyPatch) -> None:
    data = make_input()
    proposal = pending(data)

    def unexpected(*args: Decimal) -> tuple[Decimal, Decimal, Decimal]:
        raise RuntimeError("unexpected failure")

    monkeypatch.setattr("app.paper_trading.engine.entry_amounts", unexpected)
    with pytest.raises(RuntimeError, match="unexpected failure"):
        approve_proposal(proposal, PROPOSAL_ID, data)
    assert proposal.fill is None
