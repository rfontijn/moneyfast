"""Deterministic LONG crypto-spot sizing under caller-supplied assumptions."""

from decimal import (
    ROUND_CEILING,
    ROUND_FLOOR,
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DecimalException,
    DivisionByZero,
    Inexact,
    InvalidOperation,
    Overflow,
    Underflow,
    localcontext,
)

from app.domain.market import (
    FeeRateOrigin,
    InvalidTradingValueError,
    MarketStatus,
    MarketType,
    RoundingDirection,
    meets_minimum_base_quantity,
    meets_minimum_quote_notional,
    round_price,
    round_quantity_down,
)
from app.risk.models import (
    RiskAssessment,
    RiskAssessmentInput,
    RiskAssessmentStatus,
    RiskLimits,
)
from app.strategies.models import StrategyDirection

_DISCLAIMER = (
    "Estimate based on supplied snapshots and assumptions only; "
    "not order authorization, an executable-price guarantee or a guaranteed stop fill."
)
_RULE_FIELDS = (
    "price_step",
    "quantity_step",
    "minimum_base_quantity",
    "minimum_quote_notional",
)


def _context(*, precision: int = 512, rounding: str = ROUND_HALF_EVEN) -> Context:
    traps = [InvalidOperation, DivisionByZero, Overflow, Underflow]
    if precision == 512:
        traps.append(Inexact)
    return Context(prec=precision, rounding=rounding, Emax=999999, Emin=-999999, traps=traps)


def _reject(reason: str) -> RiskAssessment:
    return RiskAssessment(
        status=RiskAssessmentStatus.REJECTED,
        reasons=(reason,),
        explanation=f"Rejected: {reason}. {_DISCLAIMER}",
    )


def _check_alignment(data: RiskAssessmentInput) -> None:
    for name, instrument_id in (
        ("signal", data.signal.instrument_id),
        ("ticker", data.ticker.instrument_id),
        ("trading_rules", data.trading_rules.instrument_id),
    ):
        if instrument_id != data.instrument.id:
            raise ValueError(f"{name} instrument does not match instrument.id")
    for name, source in (
        ("ticker", data.ticker.source),
        ("trading_rules", data.trading_rules.source),
        ("fee_rates", data.fee_rates.source),
    ):
        if source != data.signal.source:
            raise ValueError(f"{name} source does not match signal.source")
    if data.portfolio.quote_asset != data.instrument.quote_asset:
        raise ValueError("portfolio quote_asset does not match instrument.quote_asset")
    if data.instrument.market_type is not MarketType.CRYPTO_SPOT:
        raise ValueError("only CRYPTO_SPOT instruments are supported")
    if data.signal.direction is not StrategyDirection.LONG:
        raise ValueError("only LONG signals are supported")


class RiskEngine:
    """Stateless advice only: cannot create, authorize or execute an order."""

    def __init__(self, limits: RiskLimits) -> None:
        self._limits = limits

    def assess(self, data: RiskAssessmentInput) -> RiskAssessment:
        _check_alignment(data)
        reason = self._unavailable(data)
        if reason is not None:
            return _reject(reason)
        try:
            with localcontext(_context()):
                return self._calculate(data)
        except DecimalException:
            return _reject("arithmetic_not_supported")
        except InvalidTradingValueError:
            return _reject("step_rounding_not_supported")

    def _unavailable(self, data: RiskAssessmentInput) -> str | None:
        if not data.instrument.is_active:
            return "instrument_inactive"
        if data.trading_rules.market_status is not MarketStatus.OPEN:
            return "market_not_open"
        for field in _RULE_FIELDS:
            if getattr(data.trading_rules, field) is None:
                return f"rule_missing:{field}"
        if data.ticker.best_bid is None or data.ticker.best_ask is None:
            return "quotes_missing"
        if data.ticker.best_bid > data.ticker.best_ask:
            return "quotes_crossed"
        if data.fee_rates.taker_fee_rate is None:
            return "taker_fee_missing"
        if data.fee_rates.origin is not FeeRateOrigin.ACCOUNT:
            return "fee_origin_not_account"
        if data.signal.signal_time > data.evaluated_at:
            return "timestamp_future:signal"
        for name, observed_at, max_age in (
            ("ticker", data.ticker.timestamp, self._limits.max_quote_age_seconds),
            ("rules", data.trading_rules.observed_at, self._limits.max_rules_age_seconds),
            ("fees", data.fee_rates.observed_at, self._limits.max_fee_age_seconds),
        ):
            age = data.evaluated_at - observed_at
            age_microseconds = (age.days * 86400 + age.seconds) * 1000000 + age.microseconds
            if age_microseconds < 0:
                return f"timestamp_future:{name}"
            if age_microseconds > max_age * 1000000:
                return f"data_stale:{name}"
        if data.portfolio.open_positions >= self._limits.max_open_positions:
            return "max_open_positions"
        return None

    def _calculate(self, data: RiskAssessmentInput) -> RiskAssessment:
        limits = self._limits
        portfolio = data.portfolio
        rules = data.trading_rules
        bid, ask = data.ticker.best_bid, data.ticker.best_ask
        fee = data.fee_rates.taker_fee_rate
        assert bid is not None and ask is not None and fee is not None
        assert rules.quantity_step is not None
        down = _context(precision=64, rounding=ROUND_FLOOR)
        up = _context(precision=64, rounding=ROUND_CEILING)

        mid = (ask + bid) / Decimal(2)
        spread_amount = ask - bid
        # Cross multiplication preserves exact acceptance at the configured boundaries.
        if spread_amount > limits.max_spread_fraction * mid:
            return _reject("spread_limit")
        reference = data.signal.reference_entry_price
        if abs(ask - reference) > limits.max_entry_deviation_fraction * reference:
            return _reject("entry_deviation_limit")
        spread = up.divide(spread_amount, mid)

        entry_price = round_price(ask, rules, RoundingDirection.UP)
        entry_fill = entry_price * (1 + limits.max_slippage_fraction)
        stop_price = round_price(data.signal.stop_loss, rules, RoundingDirection.DOWN)
        target_price = round_price(data.signal.take_profit, rules, RoundingDirection.DOWN)
        sell_factor = (1 - spread / Decimal(2)) * (1 - limits.max_slippage_fraction)
        stop_fill = stop_price * sell_factor
        target_fill = target_price * sell_factor
        if stop_fill <= 0 or target_fill <= 0:
            return _reject("sell_fill_not_positive")
        if stop_price >= entry_price or target_price <= entry_price:
            return _reject("price_levels_invalid")

        entry_cost = entry_fill * (1 + fee)
        net_stop = stop_fill * (1 - fee)
        net_target = target_fill * (1 - fee)
        risk = entry_cost - net_stop
        reward = net_target - entry_cost
        if risk <= 0:
            return _reject("risk_not_positive")
        if reward <= 0:
            return _reject("reward_not_positive")
        ratio = down.divide(reward, risk)
        if ratio < limits.min_reward_risk_ratio:
            return _reject("reward_risk_limit")

        daily_limit = portfolio.day_start_equity * limits.max_daily_loss_fraction
        remaining_daily = daily_limit - portfolio.daily_loss
        if remaining_daily <= 0:
            return _reject("daily_loss_limit")
        trade_budget = portfolio.equity * limits.max_risk_per_trade_fraction
        budget = min(trade_budget, remaining_daily)
        remaining_exposure = (
            portfolio.equity * limits.max_instrument_exposure_fraction
            - portfolio.instrument_exposure
        )
        if remaining_exposure <= 0:
            return _reject("instrument_exposure_limit")
        if portfolio.available_quote_balance <= 0:
            return _reject("quote_balance_unavailable")
        maximum_quantity = min(
            down.divide(budget, risk),
            down.divide(remaining_exposure, entry_cost),
            down.divide(portfolio.available_quote_balance, entry_cost),
        )
        if maximum_quantity < rules.quantity_step:
            return _reject("quantity_rounds_to_zero")
        quantity = round_quantity_down(maximum_quantity, rules)
        if not meets_minimum_base_quantity(quantity, rules):
            return _reject("minimum_base_quantity")
        if not meets_minimum_quote_notional(entry_price, quantity, rules):
            return _reject("minimum_quote_notional")

        estimated_risk = quantity * risk
        estimated_reward = quantity * reward
        estimated_cost = quantity * entry_cost
        if estimated_risk > budget:
            return _reject("risk_budget_exceeded")
        if estimated_cost > remaining_exposure:
            return _reject("instrument_exposure_limit")
        if estimated_cost > portfolio.available_quote_balance:
            return _reject("quote_balance_exceeded")
        return RiskAssessment(
            status=RiskAssessmentStatus.ELIGIBLE,
            reasons=(),
            quantity=quantity,
            estimated_entry_fill=entry_fill,
            estimated_stop_fill=stop_fill,
            estimated_target_fill=target_fill,
            estimated_risk=estimated_risk,
            estimated_reward=estimated_reward,
            reward_risk_ratio=ratio,
            explanation=f"Eligible within supplied limits. {_DISCLAIMER}",
        )
