"""Pure paper-position closing and valuation tests; no clock or database."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal, DecimalException, getcontext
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
    TradingRules,
)
from app.domain.market.values import AssetCode
from app.paper_trading.calculations import entry_amounts, exit_amounts, stop_value
from app.paper_trading.closing import (
    PaperCloseOutcome,
    PaperClosePolicy,
    PaperCloseRequest,
    PaperPositionStatus,
    close_position,
)
from app.paper_trading.ledger import (
    PaperAccount,
    PaperLedgerError,
    PaperPosition,
    account_summary,
    portfolio_snapshot,
)
from app.risk import PortfolioRiskSnapshot

D = Decimal
T0 = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
T1 = T0 + timedelta(seconds=10)
BTC = InstrumentId(UUID("00000000-0000-4000-8000-000000000001"))
OTHER = InstrumentId(UUID("00000000-0000-4000-8000-000000000002"))
CLOSE_ID = UUID("00000000-0000-4000-8000-000000000003")


def make_position(
    *,
    proposal_id: UUID = CLOSE_ID,
    quantity: Decimal = D("2"),
    entry_price: Decimal = D("10"),
    entry_fee_rate: Decimal = D("0.01"),
    stop_fill: Decimal = D("8"),
    filled_at: datetime = T0,
    instrument_id: InstrumentId = BTC,
    quote_asset: AssetCode = "EUR",
) -> PaperPosition:
    notional, fee, total_cost = entry_amounts(quantity, entry_price, entry_fee_rate)
    return PaperPosition(
        proposal_id=proposal_id,
        instrument_id=instrument_id,
        source="bitvavo",
        quote_asset=quote_asset,
        filled_at=filled_at,
        quantity=quantity,
        entry_price=entry_price,
        fee_rate=entry_fee_rate,
        notional=notional,
        fee=fee,
        total_cost=total_cost,
        stop_fill=stop_fill,
        stop_value=stop_value(quantity, stop_fill, entry_fee_rate),
    )


def make_rules(
    *,
    instrument_id: InstrumentId = BTC,
    source: str = "bitvavo",
    observed_at: datetime = T1,
    market_status: MarketStatus = MarketStatus.OPEN,
    price_step: Decimal | None = D("0.05"),
    quantity_step: Decimal | None = D("0.1"),
    minimum_base_quantity: Decimal | None = D("0.1"),
    minimum_quote_notional: Decimal | None = D("1"),
) -> TradingRules:
    return TradingRules(
        instrument_id=instrument_id,
        source=source,
        observed_at=observed_at,
        market_status=market_status,
        price_step=price_step,
        quantity_step=quantity_step,
        minimum_base_quantity=minimum_base_quantity,
        minimum_quote_notional=minimum_quote_notional,
    )


def make_fees(
    *,
    source: str = "bitvavo",
    observed_at: datetime = T1,
    origin: FeeRateOrigin = FeeRateOrigin.ACCOUNT,
    taker_fee_rate: Decimal | None = D("0.02"),
) -> FeeRates:
    return FeeRates(
        source=source,
        observed_at=observed_at,
        origin=origin,
        maker_fee_rate=None,
        taker_fee_rate=taker_fee_rate,
    )


def make_request(
    *,
    evaluated_at: datetime = T1,
    price_observed_at: datetime | None = None,
    reference_price: Decimal = D("10.12"),
    instrument: Instrument | None = None,
    rules: TradingRules | None = None,
    fees: FeeRates | None = None,
    policy: PaperClosePolicy | None = None,
    close_id: UUID = CLOSE_ID,
) -> PaperCloseRequest:
    if instrument is None:
        instrument = Instrument(
            id=BTC,
            symbol="BTC-EUR",
            base_asset="BTC",
            quote_asset="EUR",
            market_type=MarketType.CRYPTO_SPOT,
        )
    if policy is None:
        policy = PaperClosePolicy(
            max_price_age_seconds=10,
            max_rules_age_seconds=10,
            max_fee_age_seconds=10,
            slippage_fraction=D("0.01"),
        )
    return PaperCloseRequest(
        close_id=close_id,
        evaluated_at=evaluated_at,
        reference_price=reference_price,
        price_observed_at=evaluated_at if price_observed_at is None else price_observed_at,
        instrument=instrument,
        trading_rules=rules or make_rules(observed_at=evaluated_at),
        fee_rates=fees or make_fees(observed_at=evaluated_at),
        policy=policy,
    )


def evaluate(
    position: PaperPosition | None = None,
    request: PaperCloseRequest | None = None,
    *,
    last_observed: datetime | None = None,
    last_activity_at: datetime = T0,
) -> PaperCloseOutcome:
    return close_position(
        make_position() if position is None else position,
        make_request() if request is None else request,
        last_observed,
        last_activity_at,
    )


def test_exit_amounts_include_exit_fee_and_realized_pnl_exactly() -> None:
    assert exit_amounts(D("2"), D("9.999"), D("0.02"), D("20.2")) == (
        D("19.998"),
        D("0.39996"),
        D("19.59804"),
        D("-0.60196"),
    )


def test_closing_calculates_a_full_synthetic_sell_with_price_step_and_slippage() -> None:
    result = evaluate()
    assert result.reasons == ()
    assert result.position is not None
    position = result.position
    assert position.status is PaperPositionStatus.CLOSED
    assert position.quantity == D("2")
    assert position.exit_price == D("9.999")
    assert position.exit_notional == D("19.998")
    assert position.exit_fee == D("0.39996")
    assert position.net_proceeds == D("19.59804")
    assert position.realized_pnl == D("-0.60196")


@pytest.mark.parametrize(
    ("reference_price", "fee_rate", "expected_pnl"),
    [
        (D("12"), D("0"), D("3.8")),
        (D("10.12"), D("0"), D("0")),
        (D("10.12"), D("1"), D("-20.2")),
    ],
)
def test_profit_break_even_and_fee_edges(
    reference_price: Decimal, fee_rate: Decimal, expected_pnl: Decimal
) -> None:
    request = make_request(
        reference_price=reference_price,
        fees=make_fees(taker_fee_rate=fee_rate),
        policy=PaperClosePolicy(
            max_price_age_seconds=10,
            max_rules_age_seconds=10,
            max_fee_age_seconds=10,
            slippage_fraction=D("0"),
        ),
    )
    result = evaluate(request=request)
    assert result.position is not None
    assert result.position.realized_pnl == expected_pnl


def test_quantity_must_already_be_on_the_exchange_step() -> None:
    result = evaluate(position=make_position(quantity=D("2.05")))
    assert result.position is None
    assert result.reasons == ("quantity_not_on_step",)


def test_price_rounding_that_would_produce_zero_is_rejected() -> None:
    result = evaluate(request=make_request(reference_price=D("0.01")))
    assert result.position is None
    assert result.reasons == ("step_rounding_not_supported",)


def test_minimum_base_quantity_boundary_and_failure() -> None:
    exact_rules = make_rules(minimum_base_quantity=D("2"))
    exact = evaluate(request=make_request(rules=exact_rules))
    assert exact.position is not None

    above_rules = make_rules(minimum_base_quantity=D("2.0001"))
    below = evaluate(request=make_request(rules=above_rules))
    assert below.position is None
    assert below.reasons == ("minimum_base_quantity",)


def test_minimum_quote_notional_boundary_and_failure() -> None:
    # 10.12 rounds down to 10.10, then 1% slippage gives 9.999; quantity is 2.
    exact_rules = make_rules(minimum_quote_notional=D("19.998"))
    exact = evaluate(request=make_request(rules=exact_rules))
    assert exact.position is not None

    above_rules = make_rules(minimum_quote_notional=D("19.9981"))
    below = evaluate(request=make_request(rules=above_rules))
    assert below.position is None
    assert below.reasons == ("minimum_quote_notional",)


@pytest.mark.parametrize(
    ("rules", "expected"),
    [
        (make_rules(price_step=None), "rule_missing:price_step"),
        (make_rules(quantity_step=None), "rule_missing:quantity_step"),
        (make_rules(minimum_base_quantity=None), "rule_missing:minimum_base_quantity"),
        (make_rules(minimum_quote_notional=None), "rule_missing:minimum_quote_notional"),
        (make_rules(market_status=MarketStatus.CLOSED), "market_not_open"),
    ],
)
def test_missing_or_unavailable_rules_are_explicit(rules: TradingRules, expected: str) -> None:
    result = evaluate(request=make_request(rules=rules))
    assert result.position is None
    assert expected in result.reasons


def test_inactive_instrument_is_rejected_without_a_position() -> None:
    instrument = Instrument(
        id=BTC,
        symbol="BTC-EUR",
        base_asset="BTC",
        quote_asset="EUR",
        market_type=MarketType.CRYPTO_SPOT,
        is_active=False,
    )
    result = evaluate(request=make_request(instrument=instrument))
    assert result.position is None
    assert result.reasons == ("instrument_inactive",)


def test_account_taker_fee_is_required_and_must_be_account_sourced() -> None:
    no_fee = evaluate(request=make_request(fees=make_fees(taker_fee_rate=None)))
    assert no_fee.position is None
    assert "taker_fee_missing" in no_fee.reasons

    for origin in (FeeRateOrigin.PUBLISHED_SCHEDULE, FeeRateOrigin.ESTIMATE):
        unknown_origin = evaluate(request=make_request(fees=make_fees(origin=origin)))
        assert unknown_origin.position is None
        assert "fee_origin_not_account" in unknown_origin.reasons


@pytest.mark.parametrize(
    ("field", "observed_at", "expected"),
    [
        ("price", T1 + timedelta(microseconds=1), "timestamp_future:price"),
        ("rules", T1 + timedelta(microseconds=1), "timestamp_future:rules"),
        ("fees", T1 + timedelta(microseconds=1), "timestamp_future:fees"),
        ("price", T1 - timedelta(seconds=10, microseconds=1), "data_stale:price"),
        ("rules", T1 - timedelta(seconds=10, microseconds=1), "data_stale:rules"),
        ("fees", T1 - timedelta(seconds=10, microseconds=1), "data_stale:fees"),
    ],
)
def test_future_and_stale_observations_are_rejected(
    field: str, observed_at: datetime, expected: str
) -> None:
    request = make_request(
        price_observed_at=observed_at if field == "price" else T1,
        rules=make_rules(observed_at=observed_at if field == "rules" else T1),
        fees=make_fees(observed_at=observed_at if field == "fees" else T1),
    )
    result = evaluate(request=request)
    assert result.position is None
    assert expected in result.reasons


def test_observation_exactly_at_freshness_limit_is_allowed() -> None:
    observed_at = T1 - timedelta(seconds=10)
    request = make_request(
        price_observed_at=observed_at,
        rules=make_rules(observed_at=observed_at),
        fees=make_fees(observed_at=observed_at),
    )
    assert evaluate(request=request).position is not None


def test_price_must_not_precede_entry_or_repeat_a_prior_observation() -> None:
    before_entry = evaluate(request=make_request(price_observed_at=T0 - timedelta(microseconds=1)))
    assert before_entry.position is None
    assert "price_before_entry" in before_entry.reasons

    equal = evaluate(last_observed=T1)
    assert equal.position is None
    assert equal.reasons == ("price_not_newer",)

    older = evaluate(last_observed=T1 + timedelta(microseconds=1))
    assert older.position is None
    assert older.reasons == ("price_not_newer",)


@pytest.mark.parametrize(
    ("close_request", "position"),
    [
        (
            make_request(
                instrument=Instrument(
                    id=OTHER,
                    symbol="ETH-EUR",
                    base_asset="ETH",
                    quote_asset="EUR",
                    market_type=MarketType.CRYPTO_SPOT,
                )
            ),
            make_position(),
        ),
        (
            make_request(rules=make_rules(source="other")),
            make_position(),
        ),
        (
            make_request(rules=make_rules(instrument_id=OTHER)),
            make_position(),
        ),
        (
            make_request(fees=make_fees(source="other")),
            make_position(),
        ),
        (
            make_request(
                instrument=Instrument(
                    id=BTC,
                    symbol="BTC-USD",
                    base_asset="BTC",
                    quote_asset="USD",
                    market_type=MarketType.CRYPTO_SPOT,
                )
            ),
            make_position(),
        ),
    ],
)
def test_contract_mismatches_raise_value_error(
    close_request: PaperCloseRequest, position: PaperPosition
) -> None:
    with pytest.raises(ValueError, match="contract"):
        evaluate(position=position, request=close_request)


def test_non_spot_instrument_is_a_contract_error() -> None:
    request = make_request(
        instrument=Instrument(
            id=BTC,
            symbol="BTC-EUR",
            base_asset="BTC",
            quote_asset="EUR",
            market_type=MarketType.STOCK,
        )
    )
    with pytest.raises(ValueError, match="contract"):
        evaluate(request=request)


def test_closed_position_requires_complete_fields_and_a_matching_request() -> None:
    closed = evaluate().position
    assert closed is not None

    incomplete = closed.model_dump(mode="json")
    incomplete["exit_price"] = None
    with pytest.raises(ValidationError, match="requires all closing fields"):
        PaperPosition.model_validate_json(json.dumps(incomplete))

    mismatched = closed.model_dump(mode="json")
    mismatched["close_request"]["trading_rules"]["source"] = "other"
    with pytest.raises(ValidationError, match="close request"):
        PaperPosition.model_validate_json(json.dumps(mismatched))


def test_request_policy_are_strict_frozen_and_require_explicit_values() -> None:
    with pytest.raises(ValidationError):
        PaperClosePolicy()  # type: ignore[call-arg]
    request = make_request()
    with pytest.raises(ValidationError):
        request.reference_price = D("11")  # type: ignore[misc]
    policy = PaperClosePolicy(
        max_price_age_seconds=1,
        max_rules_age_seconds=1,
        max_fee_age_seconds=1,
        slippage_fraction=D("0.1"),
    )
    with pytest.raises(ValidationError):
        policy.slippage_fraction = D("0.2")  # type: ignore[misc]
    with pytest.raises(ValidationError):
        make_request(reference_price=10.0)  # type: ignore[arg-type]
    for fraction in (D("-0.1"), D("1"), D("NaN"), D("Infinity"), 0.1):
        with pytest.raises(ValidationError):
            PaperClosePolicy(
                max_price_age_seconds=1,
                max_rules_age_seconds=1,
                max_fee_age_seconds=1,
                slippage_fraction=fraction,  # type: ignore[arg-type]
            )


def test_exit_arithmetic_overflow_is_a_business_reason_and_global_context_is_untouched() -> None:
    old_precision = getcontext().prec
    getcontext().prec = 7
    try:
        rules = make_rules(
            price_step=D("1e1000000"),
            minimum_quote_notional=D("1"),
        )
        request = make_request(
            reference_price=D("1e1000000"),
            rules=rules,
            policy=PaperClosePolicy(
                max_price_age_seconds=10,
                max_rules_age_seconds=10,
                max_fee_age_seconds=10,
                slippage_fraction=D("0"),
            ),
        )
        result = evaluate(position=make_position(quantity=D("100")), request=request)
        assert result.position is None
        assert result.reasons == ("arithmetic_not_supported",)
        assert getcontext().prec == 7
    finally:
        getcontext().prec = old_precision

    with pytest.raises(DecimalException):
        exit_amounts(D("1e1000000"), D("1e1000000"), D("0"), D("1"))


def test_cash_and_stop_valuation_do_not_double_count_realized_loss() -> None:
    position = make_position(
        quantity=D("10"),
        entry_price=D("10"),
        entry_fee_rate=D("0"),
        stop_fill=D("9"),
    )
    request = make_request(
        reference_price=D("8"),
        fees=make_fees(taker_fee_rate=D("0")),
        policy=PaperClosePolicy(
            max_price_age_seconds=10,
            max_rules_age_seconds=10,
            max_fee_age_seconds=10,
            slippage_fraction=D("0"),
        ),
    )
    closed = evaluate(position=position, request=request).position
    assert closed is not None
    assert closed.net_proceeds == D("80")
    assert closed.realized_pnl == D("-20")

    opened_today = PaperAccount(
        quote_asset="EUR",
        initial_cash=D("1000"),
        cash=D("980"),
        opened_at=T0 - timedelta(days=1),
        last_activity_at=T1,
    )
    today = portfolio_snapshot(opened_today, [closed], BTC, T1)
    assert today == PortfolioRiskSnapshot(
        quote_asset="EUR",
        equity=D("980"),
        day_start_equity=D("1000"),
        available_quote_balance=D("980"),
        daily_loss=D("20"),
        open_positions=0,
        instrument_exposure=D("0"),
    )

    yesterday_entry = make_position(
        quantity=D("10"),
        entry_price=D("10"),
        entry_fee_rate=D("0"),
        stop_fill=D("9"),
        filled_at=T0 - timedelta(days=1),
    )
    yesterday_close_request = make_request(
        evaluated_at=T1 + timedelta(days=1),
        reference_price=D("8"),
        fees=make_fees(observed_at=T1 + timedelta(days=1), taker_fee_rate=D("0")),
        policy=PaperClosePolicy(
            max_price_age_seconds=10,
            max_rules_age_seconds=10,
            max_fee_age_seconds=10,
            slippage_fraction=D("0"),
        ),
    )
    closed_yesterday_entry = evaluate(
        position=yesterday_entry,
        request=yesterday_close_request,
        last_activity_at=T0,
    ).position
    assert closed_yesterday_entry is not None
    yesterday_account = PaperAccount(
        quote_asset="EUR",
        initial_cash=D("1000"),
        cash=D("980"),
        opened_at=T0 - timedelta(days=2),
        last_activity_at=yesterday_close_request.evaluated_at,
    )
    yesterday_snapshot = portfolio_snapshot(
        yesterday_account,
        [closed_yesterday_entry],
        BTC,
        yesterday_close_request.evaluated_at,
    )
    assert yesterday_snapshot.daily_loss == D("10")


def test_closed_position_is_not_open_exposure_and_cash_mismatch_is_rejected() -> None:
    position = make_position(
        quantity=D("10"),
        entry_price=D("10"),
        entry_fee_rate=D("0"),
        stop_fill=D("9"),
    )
    closed = evaluate(
        position=position,
        request=make_request(
            reference_price=D("8"),
            fees=make_fees(taker_fee_rate=D("0")),
            policy=PaperClosePolicy(
                max_price_age_seconds=10,
                max_rules_age_seconds=10,
                max_fee_age_seconds=10,
                slippage_fraction=D("0"),
            ),
        ),
    ).position
    assert closed is not None
    account = PaperAccount(
        quote_asset="EUR",
        initial_cash=D("1000"),
        cash=D("980"),
        opened_at=T0 - timedelta(days=1),
        last_activity_at=T1,
    )
    snapshot = portfolio_snapshot(account, [closed], BTC, T1)
    assert snapshot.open_positions == 0
    assert snapshot.instrument_exposure == 0
    with pytest.raises(PaperLedgerError, match="cash"):
        portfolio_snapshot(account.model_copy(update={"cash": D("979")}), [closed], BTC, T1)


def test_account_summary_sums_realized_pnl_across_closed_positions() -> None:
    first = make_position(
        quantity=D("2"),
        entry_price=D("10"),
        entry_fee_rate=D("0"),
        stop_fill=D("8"),
    )
    second = make_position(
        proposal_id=OTHER,
        quantity=D("3"),
        entry_price=D("10"),
        entry_fee_rate=D("0"),
        stop_fill=D("8"),
    )
    first_closed = evaluate(
        position=first,
        request=make_request(
            close_id=CLOSE_ID,
            reference_price=D("12"),
            fees=make_fees(taker_fee_rate=D("0")),
            policy=PaperClosePolicy(
                max_price_age_seconds=10,
                max_rules_age_seconds=10,
                max_fee_age_seconds=10,
                slippage_fraction=D("0"),
            ),
        ),
    ).position
    second_closed = evaluate(
        position=second,
        request=make_request(
            close_id=OTHER,
            reference_price=D("8"),
            fees=make_fees(taker_fee_rate=D("0")),
            policy=PaperClosePolicy(
                max_price_age_seconds=10,
                max_rules_age_seconds=10,
                max_fee_age_seconds=10,
                slippage_fraction=D("0"),
            ),
        ),
    ).position
    assert first_closed is not None
    assert second_closed is not None

    summary = account_summary(
        PaperAccount(
            quote_asset="EUR",
            initial_cash=D("1000"),
            cash=D("1000"),
            opened_at=T0,
            last_activity_at=T1,
        ),
        [first_closed, second_closed],
    )

    assert summary.closed_positions == (first_closed, second_closed)
    assert summary.open_positions == ()
    assert summary.realized_pnl == D("-2")


def test_cash_invariant_and_valuation_accept_open_and_closed_positions_together() -> None:
    entry = make_position(
        proposal_id=OTHER,
        quantity=D("10"),
        entry_price=D("10"),
        entry_fee_rate=D("0"),
        stop_fill=D("9"),
    )
    close_request = make_request(
        reference_price=D("8"),
        fees=make_fees(taker_fee_rate=D("0")),
        policy=PaperClosePolicy(
            max_price_age_seconds=10,
            max_rules_age_seconds=10,
            max_fee_age_seconds=10,
            slippage_fraction=D("0"),
        ),
    )
    closed = evaluate(position=entry, request=close_request).position
    assert closed is not None
    still_open = make_position(
        quantity=D("10"),
        entry_price=D("10"),
        entry_fee_rate=D("0"),
        stop_fill=D("9"),
    )
    account = PaperAccount(
        quote_asset="EUR",
        initial_cash=D("1000"),
        cash=D("880"),
        opened_at=T0 - timedelta(days=1),
        last_activity_at=T1,
    )

    snapshot = portfolio_snapshot(account, [closed, still_open], BTC, T1)

    assert snapshot.equity == D("970")
    assert snapshot.day_start_equity == D("1000")
    assert snapshot.daily_loss == D("30")
    assert snapshot.open_positions == 1
    assert snapshot.instrument_exposure == D("100")


@pytest.mark.parametrize(
    ("filled_at", "expected_day_start"),
    [
        (datetime(2026, 1, 5, 23, 59, 59, 999999, tzinfo=UTC), D("990")),
        (datetime(2026, 1, 6, 0, 0, tzinfo=UTC), D("1000")),
        (datetime(2026, 1, 6, 0, 0, 0, 1, tzinfo=UTC), D("1000")),
    ],
)
def test_entry_activity_before_at_and_after_midnight(
    filled_at: datetime, expected_day_start: Decimal
) -> None:
    position = make_position(
        quantity=D("10"),
        entry_price=D("10"),
        entry_fee_rate=D("0"),
        stop_fill=D("9"),
        filled_at=filled_at,
    )
    evaluated_at = datetime(2026, 1, 6, 0, 1, tzinfo=UTC)
    account = PaperAccount(
        quote_asset="EUR",
        initial_cash=D("1000"),
        cash=D("900"),
        opened_at=datetime(2026, 1, 4, tzinfo=UTC),
        last_activity_at=evaluated_at,
    )

    snapshot = portfolio_snapshot(account, [position], BTC, evaluated_at)

    assert snapshot.day_start_equity == expected_day_start


@pytest.mark.parametrize(
    ("closed_at", "expected_day_start", "expected_loss"),
    [
        (datetime(2026, 1, 5, 23, 59, 59, 999999, tzinfo=UTC), D("980"), D("0")),
        (datetime(2026, 1, 6, 0, 0, tzinfo=UTC), D("990"), D("10")),
        (datetime(2026, 1, 6, 0, 0, 0, 1, tzinfo=UTC), D("990"), D("10")),
    ],
)
def test_midnight_close_boundary(
    closed_at: datetime, expected_day_start: Decimal, expected_loss: Decimal
) -> None:
    fill_time = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
    position = make_position(
        quantity=D("10"),
        entry_price=D("10"),
        entry_fee_rate=D("0"),
        stop_fill=D("9"),
        filled_at=fill_time,
    )
    request = make_request(
        evaluated_at=closed_at,
        price_observed_at=closed_at,
        reference_price=D("8"),
        rules=make_rules(observed_at=closed_at),
        fees=make_fees(observed_at=closed_at, taker_fee_rate=D("0")),
        policy=PaperClosePolicy(
            max_price_age_seconds=86400,
            max_rules_age_seconds=86400,
            max_fee_age_seconds=86400,
            slippage_fraction=D("0"),
        ),
    )
    result = evaluate(position=position, request=request, last_activity_at=fill_time)
    assert result.position is not None
    account = PaperAccount(
        quote_asset="EUR",
        initial_cash=D("1000"),
        cash=D("980"),
        opened_at=datetime(2026, 1, 4, tzinfo=UTC),
        last_activity_at=closed_at,
    )
    evaluated_at = max(closed_at, datetime(2026, 1, 6, tzinfo=UTC))
    snapshot = portfolio_snapshot(account, [result.position], BTC, evaluated_at)
    assert snapshot.day_start_equity == expected_day_start
    assert snapshot.daily_loss == expected_loss
