"""Offline risk assessments with explicit snapshots, no I/O or clock."""

from datetime import UTC, datetime, timedelta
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
from app.risk import (
    PortfolioRiskSnapshot,
    RiskAssessment,
    RiskAssessmentInput,
    RiskAssessmentStatus,
    RiskEngine,
    RiskLimits,
)
from app.signals.models import SUPPORTING_INDICATORS, ScoreComponents, Signal, SignalConfig
from app.strategies import EmaTrendRsiConfig, StrategyDirection

D = Decimal
T0 = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
BTC = InstrumentId(UUID("00000000-0000-4000-8000-000000000001"))
OTHER = InstrumentId(UUID("00000000-0000-4000-8000-000000000002"))
Model = TypeVar("Model", bound=DomainModel)
PROPOSAL_FIELDS = (
    "quantity",
    "estimated_entry_fill",
    "estimated_stop_fill",
    "estimated_target_fill",
    "estimated_risk",
    "estimated_reward",
    "reward_risk_ratio",
)


def revised(model: Model, **changes: Any) -> Model:
    values = {name: getattr(model, name) for name in type(model).model_fields}
    return type(model).model_validate(values | changes)


def make_limits(**changes: Any) -> RiskLimits:
    values: dict[str, Any] = {
        "max_risk_per_trade_fraction": D("0.01"),
        "max_daily_loss_fraction": D("0.05"),
        "max_instrument_exposure_fraction": D("0.5"),
        "min_reward_risk_ratio": D("2"),
        "max_spread_fraction": D("0.02"),
        "max_slippage_fraction": D("0"),
        "max_entry_deviation_fraction": D("0.02"),
        "max_open_positions": 5,
        "max_quote_age_seconds": 60,
        "max_rules_age_seconds": 60,
        "max_fee_age_seconds": 60,
    }
    return RiskLimits(**(values | changes))


def make_input(**changes: Any) -> RiskAssessmentInput:
    signal = Signal(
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
        reference_entry_price=D("100"),
        stop_loss=D("90"),
        take_profit=D("120"),
        risk_per_unit=D("10"),
        technical_score=D("80"),
        score_components=ScoreComponents(trend=D("1"), volume=D("1"), rsi=D("0.4")),
        supporting_indicators=tuple((name, D("1")) for name in SUPPORTING_INDICATORS),
        signal_config=SignalConfig(),
        explanation="Synthetic LONG reference levels, not execution prices.",
    )
    values: dict[str, Any] = {
        "signal": signal,
        "instrument": Instrument(
            id=BTC,
            symbol="BTC-EUR",
            base_asset="BTC",
            quote_asset="EUR",
            market_type=MarketType.CRYPTO_SPOT,
        ),
        "ticker": Ticker(
            instrument_id=BTC,
            source="bitvavo",
            timestamp=T0,
            last_price=D("100"),
            best_bid=D("100"),
            best_ask=D("100"),
            volume_24h=D("1"),
        ),
        "trading_rules": TradingRules(
            instrument_id=BTC,
            source="bitvavo",
            observed_at=T0,
            market_status=MarketStatus.OPEN,
            price_step=D("0.05"),
            quantity_step=D("0.001"),
            minimum_base_quantity=D("0.001"),
            minimum_quote_notional=D("5"),
        ),
        "fee_rates": FeeRates(
            source="bitvavo",
            observed_at=T0,
            origin=FeeRateOrigin.ACCOUNT,
            maker_fee_rate=None,
            taker_fee_rate=D("0"),
        ),
        "portfolio": PortfolioRiskSnapshot(
            quote_asset="EUR",
            equity=D("10000"),
            day_start_equity=D("10000"),
            available_quote_balance=D("10000"),
            daily_loss=D("0"),
            open_positions=0,
            instrument_exposure=D("0"),
        ),
        "evaluated_at": T0,
    }
    return RiskAssessmentInput(**(values | changes))


def assert_rejected(data: RiskAssessmentInput, reason: str, **limits: Any) -> None:
    result = RiskEngine(make_limits(**limits)).assess(data)
    assert result.status is RiskAssessmentStatus.REJECTED
    assert result.reasons == (reason,)
    assert all(getattr(result, name) is None for name in PROPOSAL_FIELDS)
    assert "not order authorization" in result.explanation
    assert "guaranteed stop fill" in result.explanation


def test_exact_eligible_assessment_includes_account_taker_fees_on_both_legs() -> None:
    data = make_input()
    data = revised(
        data,
        ticker=revised(data.ticker, best_bid=D("99"), best_ask=D("99")),
        signal=revised(data.signal, reference_entry_price=D("99"), take_profit=D("123")),
        fee_rates=revised(data.fee_rates, taker_fee_rate=D("0.01")),
    )
    engine = RiskEngine(make_limits())
    result = engine.assess(data)

    # Entry cost 99.99; net stop 89.10; net target 121.77.
    # Unit risk 10.89; reward 21.78. Floor(100 / 10.89, step .001) = 9.182.
    assert result == RiskAssessment(
        status=RiskAssessmentStatus.ELIGIBLE,
        reasons=(),
        quantity=D("9.182"),
        estimated_entry_fill=D("99"),
        estimated_stop_fill=D("90"),
        estimated_target_fill=D("123"),
        estimated_risk=D("99.99198"),
        estimated_reward=D("199.98396"),
        reward_risk_ratio=D("2"),
        explanation=(
            "Eligible within supplied limits. Estimate based on supplied snapshots and "
            "assumptions only; not order authorization, an executable-price guarantee "
            "or a guaranteed stop fill."
        ),
    )
    assert engine.assess(data) == result
    assert engine.assess(make_input()).quantity == D("10")
    assert engine.assess(data) == result
    assert data.signal.reference_entry_price == D("99")
    assert data.portfolio.available_quote_balance == D("10000")


def test_spread_slippage_and_taker_fees_use_the_documented_order() -> None:
    data = make_input()
    data = revised(
        data,
        ticker=revised(data.ticker, best_bid=D("99"), best_ask=D("101")),
        signal=revised(data.signal, take_profit=D("130")),
        fee_rates=revised(data.fee_rates, taker_fee_rate=D("0.01")),
    )
    limits = make_limits(max_slippage_fraction=D("0.01"), min_reward_risk_ratio=D("1"))
    result = RiskEngine(limits).assess(data)
    assert result.status is RiskAssessmentStatus.ELIGIBLE
    assert result.estimated_entry_fill == D("102.01")
    assert result.estimated_stop_fill == D("88.209")
    assert result.estimated_target_fill == D("127.413")
    assert result.quantity == D("6.368")
    assert result.estimated_risk == D("99.99791392")
    assert result.estimated_reward == D("147.15664736")


@pytest.mark.parametrize("part", ["signal", "ticker", "trading_rules", "instrument"])
def test_instrument_identity_mismatches_raise(part: str) -> None:
    data = make_input()
    model = getattr(data, part)
    changed = revised(model, **{"id" if part == "instrument" else "instrument_id": OTHER})
    with pytest.raises(ValueError, match="instrument"):
        RiskEngine(make_limits()).assess(revised(data, **{part: changed}))


@pytest.mark.parametrize("part", ["signal", "ticker", "trading_rules", "fee_rates"])
def test_source_mismatches_raise(part: str) -> None:
    data = make_input()
    changed = revised(getattr(data, part), source="other")
    with pytest.raises(ValueError, match="source"):
        RiskEngine(make_limits()).assess(revised(data, **{part: changed}))


def test_quote_asset_mismatch_raises() -> None:
    data = make_input()
    with pytest.raises(ValueError, match="quote_asset"):
        RiskEngine(make_limits()).assess(
            revised(data, portfolio=revised(data.portfolio, quote_asset="USD"))
        )


def test_non_crypto_spot_instrument_raises() -> None:
    data = make_input()
    with pytest.raises(ValueError, match="CRYPTO_SPOT"):
        RiskEngine(make_limits()).assess(
            revised(data, instrument=revised(data.instrument, market_type=MarketType.STOCK))
        )


def test_non_long_is_already_rejected_by_the_signal_contract() -> None:
    with pytest.raises(ValidationError):
        revised(make_input().signal, direction=StrategyDirection.NONE)


@pytest.mark.parametrize(
    "field", ["price_step", "quantity_step", "minimum_base_quantity", "minimum_quote_notional"]
)
def test_missing_required_rule_is_not_filled_in(field: str) -> None:
    data = make_input()
    assert_rejected(
        revised(data, trading_rules=revised(data.trading_rules, **{field: None})),
        f"rule_missing:{field}",
    )


@pytest.mark.parametrize("status", [MarketStatus.CLOSED, MarketStatus.UNKNOWN])
def test_only_open_markets_are_eligible(status: MarketStatus) -> None:
    data = make_input()
    assert_rejected(
        revised(data, trading_rules=revised(data.trading_rules, market_status=status)),
        "market_not_open",
    )


def test_invalid_market_status_fails_the_existing_contract() -> None:
    with pytest.raises(ValidationError):
        revised(make_input().trading_rules, market_status="invalid")


def test_inactive_instrument_is_rejected() -> None:
    data = make_input()
    assert_rejected(
        revised(data, instrument=revised(data.instrument, is_active=False)), "instrument_inactive"
    )


@pytest.mark.parametrize("field", ["best_bid", "best_ask"])
def test_missing_quote_is_rejected(field: str) -> None:
    data = make_input()
    assert_rejected(revised(data, ticker=revised(data.ticker, **{field: None})), "quotes_missing")


def test_crossed_quotes_fail_the_existing_ticker_contract() -> None:
    with pytest.raises(ValidationError, match="best_bid"):
        revised(make_input().ticker, best_bid=D("101"))


@pytest.mark.parametrize(
    ("part", "field", "name"),
    [
        ("ticker", "timestamp", "ticker"),
        ("trading_rules", "observed_at", "rules"),
        ("fee_rates", "observed_at", "fees"),
    ],
)
@pytest.mark.parametrize(
    ("age", "reason"),
    [
        (timedelta(seconds=60, microseconds=1), "data_stale"),
        (timedelta(microseconds=-1), "timestamp_future"),
    ],
)
def test_stale_and_future_observations_are_rejected(
    part: str, field: str, name: str, age: timedelta, reason: str
) -> None:
    data = make_input()
    changed = revised(getattr(data, part), **{field: T0 - age})
    assert_rejected(revised(data, **{part: changed}), f"{reason}:{name}")


def test_signal_from_after_the_evaluation_time_is_rejected() -> None:
    data = make_input(evaluated_at=T0 - timedelta(microseconds=1))
    data = revised(
        data,
        ticker=revised(data.ticker, timestamp=data.evaluated_at),
        trading_rules=revised(data.trading_rules, observed_at=data.evaluated_at),
        fee_rates=revised(data.fee_rates, observed_at=data.evaluated_at),
    )
    assert_rejected(data, "timestamp_future:signal")


def test_exact_age_limits_are_inclusive() -> None:
    data = make_input(evaluated_at=T0 + timedelta(seconds=60))
    assert RiskEngine(make_limits()).assess(data).status is RiskAssessmentStatus.ELIGIBLE


@pytest.mark.parametrize("origin", [FeeRateOrigin.ESTIMATE, FeeRateOrigin.PUBLISHED_SCHEDULE])
def test_non_account_fees_are_not_accepted(origin: FeeRateOrigin) -> None:
    data = make_input()
    assert_rejected(
        revised(data, fee_rates=revised(data.fee_rates, origin=origin)), "fee_origin_not_account"
    )


def test_unknown_fee_is_not_treated_as_zero() -> None:
    data = make_input()
    assert_rejected(
        revised(data, fee_rates=revised(data.fee_rates, taker_fee_rate=None)), "taker_fee_missing"
    )
    assert RiskEngine(make_limits()).assess(data).status is RiskAssessmentStatus.ELIGIBLE


def test_maker_fee_is_not_used() -> None:
    data = make_input()
    other = revised(data, fee_rates=revised(data.fee_rates, maker_fee_rate=D("1")))
    assert RiskEngine(make_limits()).assess(data) == RiskEngine(make_limits()).assess(other)


@pytest.mark.parametrize(("limit", "eligible"), [("0.02", True), ("0.019999999999", False)])
def test_spread_limit_including_exact_boundary(limit: str, eligible: bool) -> None:
    data = make_input()
    data = revised(
        data,
        ticker=revised(data.ticker, best_bid=D("99"), best_ask=D("101")),
        signal=revised(data.signal, take_profit=D("130")),
    )
    if eligible:
        assert RiskEngine(make_limits(max_spread_fraction=D(limit))).assess(data).status is (
            RiskAssessmentStatus.ELIGIBLE
        )
    else:
        assert_rejected(data, "spread_limit", max_spread_fraction=D(limit))


@pytest.mark.parametrize("ask", ["99", "101"])
def test_entry_deviation_uses_absolute_difference_and_inclusive_boundary(ask: str) -> None:
    data = make_input()
    data = revised(
        data,
        ticker=revised(data.ticker, best_bid=D(ask), best_ask=D(ask)),
        signal=revised(data.signal, take_profit=D("130")),
    )
    assert (
        RiskEngine(make_limits(max_entry_deviation_fraction=D("0.01"))).assess(data).status
        is RiskAssessmentStatus.ELIGIBLE
    )
    assert_rejected(data, "entry_deviation_limit", max_entry_deviation_fraction=D("0.009999"))


@pytest.mark.parametrize("loss", ["500", "501"])
def test_daily_limit_reached_or_exceeded(loss: str) -> None:
    data = make_input()
    assert_rejected(
        revised(data, portfolio=revised(data.portfolio, daily_loss=D(loss))), "daily_loss_limit"
    )


def test_daily_budget_uses_day_start_equity_and_limits_the_trade_budget() -> None:
    data = make_input()
    data = revised(
        data, portfolio=revised(data.portfolio, day_start_equity=D("20000"), daily_loss=D("950"))
    )
    result = RiskEngine(make_limits()).assess(data)
    assert result.quantity == D("5")
    assert result.estimated_risk == D("50")
    assert RiskEngine(make_limits()).assess(make_input()).estimated_risk == D("100")


def test_trade_budget_uses_current_equity() -> None:
    data = make_input()
    data = revised(data, portfolio=revised(data.portfolio, equity=D("5000")))
    result = RiskEngine(make_limits()).assess(data)
    assert result.quantity == D("5")
    assert result.estimated_risk == D("50")


def test_position_count_is_checked_before_admission() -> None:
    data = make_input()
    assert_rejected(
        revised(data, portfolio=revised(data.portfolio, open_positions=5)), "max_open_positions"
    )
    allowed = revised(data, portfolio=revised(data.portfolio, open_positions=4))
    assert RiskEngine(make_limits()).assess(allowed).status is RiskAssessmentStatus.ELIGIBLE


@pytest.mark.parametrize("exposure", ["5000", "5001"])
def test_exhausted_instrument_exposure_is_rejected(exposure: str) -> None:
    data = make_input()
    assert_rejected(
        revised(data, portfolio=revised(data.portfolio, instrument_exposure=D(exposure))),
        "instrument_exposure_limit",
    )


def test_exposure_caps_the_quantity_including_entry_fees() -> None:
    data = make_input()
    data = revised(
        data,
        ticker=revised(data.ticker, best_bid=D("99"), best_ask=D("99")),
        signal=revised(data.signal, reference_entry_price=D("99"), take_profit=D("123")),
        fee_rates=revised(data.fee_rates, taker_fee_rate=D("0.01")),
        portfolio=revised(data.portfolio, instrument_exposure=D("4900.01")),
    )
    result = RiskEngine(make_limits()).assess(data)
    assert result.status is RiskAssessmentStatus.ELIGIBLE
    assert result.quantity == D("1")


def test_balance_caps_quantity_including_slippage_and_entry_fees() -> None:
    data = make_input()
    data = revised(
        data,
        signal=revised(data.signal, take_profit=D("140")),
        fee_rates=revised(data.fee_rates, taker_fee_rate=D("0.01")),
        portfolio=revised(data.portfolio, available_quote_balance=D("102.01")),
    )
    result = RiskEngine(make_limits(max_slippage_fraction=D("0.01"))).assess(data)
    assert result.status is RiskAssessmentStatus.ELIGIBLE
    assert result.quantity == D("1")
    assert_rejected(
        revised(data, portfolio=revised(data.portfolio, available_quote_balance=D("0"))),
        "quote_balance_unavailable",
    )


def test_quantity_rounding_and_base_minimum_are_separate() -> None:
    data = make_input()
    data = revised(
        data,
        portfolio=revised(data.portfolio, available_quote_balance=D("10.3")),
        trading_rules=revised(
            data.trading_rules, quantity_step=D("0.05"), minimum_base_quantity=D("0.1")
        ),
    )
    assert RiskEngine(make_limits()).assess(data).quantity == D("0.10")
    assert_rejected(
        revised(data, trading_rules=revised(data.trading_rules, minimum_base_quantity=D("0.101"))),
        "minimum_base_quantity",
    )


def test_quote_minimum_equality_and_under_minimum() -> None:
    data = make_input()
    equal = revised(data, portfolio=revised(data.portfolio, available_quote_balance=D("5")))
    assert RiskEngine(make_limits()).assess(equal).quantity == D("0.05")
    smaller = revised(data, portfolio=revised(data.portfolio, available_quote_balance=D("4.999")))
    assert_rejected(smaller, "minimum_quote_notional")


def test_slippage_does_not_inflate_the_price_used_for_the_notional_minimum() -> None:
    data = make_input()
    data = revised(
        data,
        signal=revised(data.signal, take_profit=D("130")),
        portfolio=revised(data.portfolio, available_quote_balance=D("5.04")),
        trading_rules=revised(data.trading_rules, quantity_step=D("0.0001")),
    )
    # Quantity floor(5.04 / 101, 0.0001) = 0.0499: 100 × 0.0499 = 4.99 < 5, while the
    # slippage-inflated fill 101 × 0.0499 = 5.0399 would wrongly pass the minimum.
    assert_rejected(data, "minimum_quote_notional", max_slippage_fraction=D("0.01"))


def test_rounding_to_zero_does_not_produce_a_proposal() -> None:
    data = make_input()
    data = revised(
        data,
        portfolio=revised(data.portfolio, available_quote_balance=D("4.99")),
        trading_rules=revised(data.trading_rules, quantity_step=D("0.05")),
    )
    assert_rejected(data, "quantity_rounds_to_zero")


def test_all_price_levels_are_rounded_before_costs_and_sizing() -> None:
    data = make_input()
    data = revised(
        data,
        ticker=revised(data.ticker, best_bid=D("100.03"), best_ask=D("100.03")),
        signal=revised(data.signal, stop_loss=D("90.04"), take_profit=D("120.04")),
    )
    result = RiskEngine(make_limits(min_reward_risk_ratio=D("1"))).assess(data)
    assert result.status is RiskAssessmentStatus.ELIGIBLE
    assert result.estimated_entry_fill == D("100.05")
    assert result.estimated_stop_fill == D("90.00")
    assert result.estimated_target_fill == D("120.00")
    assert result.quantity == D("9.950")
    assert result.estimated_risk == D("99.9975")


def test_stop_rounding_to_zero_is_rejected() -> None:
    data = make_input()
    assert_rejected(
        revised(data, signal=revised(data.signal, stop_loss=D("0.04"))),
        "step_rounding_not_supported",
    )


def test_price_rounding_cannot_collapse_target_to_entry() -> None:
    data = make_input()
    assert_rejected(
        revised(data, signal=revised(data.signal, take_profit=D("100.04"))), "price_levels_invalid"
    )


def test_stop_must_still_be_below_current_entry() -> None:
    data = make_input()
    data = revised(
        data,
        signal=revised(data.signal, stop_loss=D("99")),
        ticker=revised(data.ticker, best_bid=D("98"), best_ask=D("98")),
    )
    assert_rejected(data, "price_levels_invalid")


@pytest.mark.parametrize("fee", ["0.1", "1"])
def test_non_positive_net_reward_is_rejected(fee: str) -> None:
    data = make_input()
    data = revised(
        data,
        signal=revised(data.signal, take_profit=D("110")),
        fee_rates=revised(data.fee_rates, taker_fee_rate=D(fee)),
    )
    assert_rejected(data, "reward_not_positive")


def test_reward_risk_boundary_is_inclusive_and_never_rounded_up() -> None:
    data = make_input()
    assert RiskEngine(make_limits()).assess(data).reward_risk_ratio == D("2")
    assert_rejected(data, "reward_risk_limit", min_reward_risk_ratio=D("2.00000000000000000001"))
    data = revised(data, signal=revised(data.signal, take_profit=D("119.99")))
    assert_rejected(data, "reward_risk_limit")


def test_unrepresentable_arithmetic_fails_closed() -> None:
    data = make_input()
    data = revised(
        data, portfolio=revised(data.portfolio, equity=D("1E+600"), instrument_exposure=D("1"))
    )
    assert_rejected(data, "arithmetic_not_supported")


def test_unexpected_error_is_not_converted_to_eligible(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*args: object) -> RiskAssessment:
        raise RuntimeError("unexpected failure")

    monkeypatch.setattr(RiskEngine, "_calculate", broken)
    with pytest.raises(RuntimeError, match="unexpected failure"):
        RiskEngine(make_limits()).assess(make_input())


@pytest.mark.parametrize(
    "field",
    [
        "max_risk_per_trade_fraction",
        "max_daily_loss_fraction",
        "max_instrument_exposure_fraction",
    ],
)
@pytest.mark.parametrize("value", [D("0"), D("-0.01"), D("1.0001"), D("NaN"), 0.01])
def test_fraction_limits_are_positive_and_at_most_one(field: str, value: Any) -> None:
    with pytest.raises(ValidationError):
        make_limits(**{field: value})


@pytest.mark.parametrize(
    "field", ["max_spread_fraction", "max_slippage_fraction", "max_entry_deviation_fraction"]
)
@pytest.mark.parametrize("value", [D("-0.01"), D("1"), D("NaN"), D("Infinity"), 0.01])
def test_cost_limits_are_non_negative_and_below_one(field: str, value: Any) -> None:
    with pytest.raises(ValidationError):
        make_limits(**{field: value})


@pytest.mark.parametrize("value", [D("0"), D("-1"), D("NaN"), D("Infinity"), 2.0])
def test_reward_risk_limit_must_be_positive_decimal(value: Any) -> None:
    with pytest.raises(ValidationError):
        make_limits(min_reward_risk_ratio=value)


@pytest.mark.parametrize(
    "field",
    [
        "max_open_positions",
        "max_quote_age_seconds",
        "max_rules_age_seconds",
        "max_fee_age_seconds",
    ],
)
@pytest.mark.parametrize("value", [0, -1, 1.0, True])
def test_count_and_age_limits_are_positive_strict_integers(field: str, value: Any) -> None:
    with pytest.raises(ValidationError):
        make_limits(**{field: value})


@pytest.mark.parametrize("field", tuple(RiskLimits.model_fields))
def test_every_limit_is_required(field: str) -> None:
    values = make_limits().model_dump()
    del values[field]
    with pytest.raises(ValidationError):
        RiskLimits(**values)


@pytest.mark.parametrize(
    "field",
    [
        "equity",
        "day_start_equity",
        "available_quote_balance",
        "daily_loss",
        "instrument_exposure",
    ],
)
@pytest.mark.parametrize("value", [D("-1"), D("NaN"), D("Infinity"), 1.0])
def test_portfolio_amounts_are_non_negative_finite_decimals(field: str, value: Any) -> None:
    with pytest.raises(ValidationError):
        revised(make_input().portfolio, **{field: value})


@pytest.mark.parametrize("field", ["equity", "day_start_equity"])
def test_equity_cannot_be_zero(field: str) -> None:
    with pytest.raises(ValidationError):
        revised(make_input().portfolio, **{field: D("0")})


def test_naive_evaluation_time_is_rejected() -> None:
    with pytest.raises(ValidationError):
        make_input(evaluated_at=datetime(2026, 1, 5, 10, 0))


@pytest.mark.parametrize("field", PROPOSAL_FIELDS)
def test_output_validator_requires_all_eligible_values_and_no_rejected_values(field: str) -> None:
    eligible = RiskEngine(make_limits()).assess(make_input())
    with pytest.raises(ValidationError):
        revised(eligible, **{field: None})
    rejected = RiskAssessment(
        status=RiskAssessmentStatus.REJECTED, reasons=("quotes_missing",), explanation="Unavailable"
    )
    with pytest.raises(ValidationError):
        revised(rejected, **{field: D("1")})


def test_output_reasons_must_match_status_and_models_are_frozen() -> None:
    eligible = RiskEngine(make_limits()).assess(make_input())
    with pytest.raises(ValidationError):
        revised(eligible, reasons=("rejected",))
    with pytest.raises(ValidationError):
        RiskAssessment(status=RiskAssessmentStatus.REJECTED, reasons=(), explanation="Invalid")
    with pytest.raises(ValidationError):
        eligible.quantity = D("999")  # type: ignore[misc]
    with pytest.raises(ValidationError):
        make_limits().max_open_positions = 100  # type: ignore[misc]


def test_eligible_outcome_is_advice_only_and_not_an_order() -> None:
    result = RiskEngine(make_limits()).assess(make_input())
    assert result.status is RiskAssessmentStatus.ELIGIBLE
    assert set(RiskAssessment.model_fields) == {
        "status",
        "reasons",
        "explanation",
        *PROPOSAL_FIELDS,
    }
    public = {name for name in dir(RiskEngine) if not name.startswith("_")}
    assert public == {"assess"}
    assert "not order authorization" in result.explanation
    assert "executable-price guarantee" in result.explanation


def test_results_ignore_global_decimal_precision_rounding_and_traps() -> None:
    data = make_input()
    data = revised(
        data,
        ticker=revised(data.ticker, best_bid=D("98"), best_ask=D("101")),
        signal=revised(data.signal, take_profit=D("140")),
        fee_rates=revised(data.fee_rates, taker_fee_rate=D("0.0025")),
    )
    engine = RiskEngine(make_limits(max_spread_fraction=D("0.04")))
    expected = engine.assess(data)
    assert expected.status is RiskAssessmentStatus.ELIGIBLE
    with localcontext() as context:
        context.prec = 2
        context.rounding = ROUND_UP
        context.Emax = 2
        context.Emin = -2
        context.traps[Inexact] = True
        assert engine.assess(data) == expected
        assert context.prec == 2
        assert context.rounding == ROUND_UP
