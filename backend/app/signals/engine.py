"""Pure signal engine: turns a LONG strategy evaluation into a traceable signal."""

from decimal import (
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
)

from app.signals.models import (
    SUPPORTING_INDICATORS,
    ScoreComponents,
    Signal,
    SignalConfig,
    SignalOutcome,
    SignalStatus,
)
from app.strategies.models import (
    EvaluationStatus,
    StrategyDirection,
    StrategyEvaluation,
    StrategyInput,
)

SIGNAL_DECIMAL_PRECISION = 34
_ZERO = Decimal(0)
_ONE = Decimal(1)
_TWO = Decimal(2)
_THREE = Decimal(3)
_TEN = Decimal(10)
_HUNDRED = Decimal(100)
_RSI_CENTER = Decimal(60)


def signal_context() -> Context:
    """Fresh decimal context for all signal arithmetic; the caller's context is untouched."""
    return Context(
        prec=SIGNAL_DECIMAL_PRECISION,
        rounding=ROUND_HALF_EVEN,
        traps=[InvalidOperation, DivisionByZero, Overflow],
    )


def _clamp_unit(value: Decimal) -> Decimal:
    if value < _ZERO:
        return _ZERO
    if value > _ONE:
        return _ONE
    return value


def compute_score_components(
    *,
    ema_9: Decimal,
    ema_50: Decimal,
    rsi_14: Decimal,
    volume: Decimal,
    volume_sma_20: Decimal,
    atr_14: Decimal,
) -> ScoreComponents:
    if atr_14 <= 0 or volume_sma_20 <= 0:
        raise ValueError("atr_14 and volume_sma_20 must be greater than 0")
    ctx = signal_context()
    trend = ctx.divide(ctx.subtract(ema_9, ema_50), ctx.multiply(_TWO, atr_14))
    relative_volume = ctx.divide(ctx.divide(volume, volume_sma_20), _TWO)
    rsi = ctx.subtract(_ONE, ctx.divide(ctx.abs(ctx.subtract(rsi_14, _RSI_CENTER)), _TEN))
    return ScoreComponents(
        trend=_clamp_unit(trend),
        volume=_clamp_unit(relative_volume),
        rsi=_clamp_unit(rsi),
    )


def compute_technical_score(components: ScoreComponents) -> Decimal:
    """Mean of the components times 100, rounded half-even to a whole number."""
    ctx = signal_context()
    total = ctx.add(ctx.add(components.trend, components.volume), components.rsi)
    percent = ctx.divide(ctx.multiply(total, _HUNDRED), _THREE)
    return percent.quantize(_ONE, rounding=ROUND_HALF_EVEN, context=ctx)


def _no_signal(*reasons: str) -> SignalOutcome:
    return SignalOutcome(status=SignalStatus.NO_SIGNAL, reasons=reasons)


def _check_alignment(strategy_input: StrategyInput, evaluation: StrategyEvaluation) -> None:
    candle = strategy_input.candle
    expected = (
        ("instrument_id", candle.instrument_id),
        ("source", candle.source),
        ("timeframe", candle.timeframe),
        ("candle_open_time", candle.open_time),
        ("candle_close_time", candle.close_time),
    )
    for name, value in expected:
        if getattr(evaluation, name) != value:
            raise ValueError(f"evaluation {name} does not match the strategy input")


class SignalEngine:
    """Stateless conversion of LONG evaluations into signals. Never executes orders."""

    def __init__(self, config: SignalConfig | None = None) -> None:
        self._config = config if config is not None else SignalConfig()

    @property
    def config(self) -> SignalConfig:
        return self._config

    def generate(
        self, strategy_input: StrategyInput, evaluation: StrategyEvaluation
    ) -> SignalOutcome:
        _check_alignment(strategy_input, evaluation)
        if evaluation.status is not EvaluationStatus.EVALUATED:
            return _no_signal(f"evaluation_not_evaluated:{evaluation.status.value}")
        if evaluation.direction is not StrategyDirection.LONG:
            return _no_signal("direction_none")

        candle = strategy_input.candle
        snapshot = strategy_input.indicators
        ema_9 = snapshot.ema_9
        ema_20 = snapshot.ema_20
        ema_50 = snapshot.ema_50
        rsi_14 = snapshot.rsi_14
        macd_histogram = snapshot.macd_histogram
        volume_sma_20 = snapshot.volume_sma_20
        atr_14 = snapshot.atr_14
        if (
            ema_9 is None
            or ema_20 is None
            or ema_50 is None
            or rsi_14 is None
            or macd_histogram is None
            or volume_sma_20 is None
            or atr_14 is None
        ):
            missing = tuple(
                f"indicator_missing:{name}"
                for name in SUPPORTING_INDICATORS
                if getattr(snapshot, name) is None
            )
            return _no_signal(*missing)
        if atr_14 <= 0:
            return _no_signal("atr_not_positive")
        if volume_sma_20 <= 0:
            return _no_signal("volume_average_not_positive")

        config = self._config
        ctx = signal_context()
        entry = candle.close
        risk_per_unit = ctx.multiply(config.atr_stop_multiplier, atr_14)
        stop_loss = ctx.subtract(entry, risk_per_unit)
        if stop_loss <= 0:
            return _no_signal("stop_loss_not_positive")
        take_profit = ctx.add(entry, ctx.multiply(config.reward_risk_ratio, risk_per_unit))
        # Rounding at 34 digits can collapse a very small risk onto the entry price.
        if not stop_loss < entry < take_profit:
            return _no_signal("price_levels_not_distinct")

        components = compute_score_components(
            ema_9=ema_9,
            ema_50=ema_50,
            rsi_14=rsi_14,
            volume=candle.volume,
            volume_sma_20=volume_sma_20,
            atr_14=atr_14,
        )
        score = compute_technical_score(components)
        supporting = (
            ("ema_9", ema_9),
            ("ema_20", ema_20),
            ("ema_50", ema_50),
            ("rsi_14", rsi_14),
            ("macd_histogram", macd_histogram),
            ("volume_sma_20", volume_sma_20),
            ("atr_14", atr_14),
        )
        explanation = (
            f"{evaluation.strategy_id} {evaluation.strategy_version} LONG signal on the "
            f"{candle.timeframe.value} candle closed at {candle.close_time.isoformat()}. "
            f"Reference entry {entry} is the candle close: a reference price, not an "
            f"executable price. Stop-loss {stop_loss} and take-profit {take_profit} use "
            f"risk per unit {risk_per_unit} ({config.atr_stop_multiplier} x atr_14) and "
            f"reward/risk {config.reward_risk_ratio}. Technical score {score}/100 (trend "
            f"{components.trend}, volume {components.volume}, rsi {components.rsi}) is a "
            "heuristic score, not a probability. No risk validation or execution."
        )
        signal = Signal(
            instrument_id=candle.instrument_id,
            source=candle.source,
            timeframe=candle.timeframe,
            candle_open_time=candle.open_time,
            candle_close_time=candle.close_time,
            signal_time=candle.close_time,
            direction=StrategyDirection.LONG,
            strategy_id=evaluation.strategy_id,
            strategy_version=evaluation.strategy_version,
            strategy_config=evaluation.config.model_copy(),
            reference_entry_price=entry,
            stop_loss=stop_loss,
            take_profit=take_profit,
            risk_per_unit=risk_per_unit,
            technical_score=score,
            score_components=components,
            supporting_indicators=supporting,
            signal_config=config,
            explanation=explanation,
        )
        return SignalOutcome(
            status=SignalStatus.SIGNAL, signal=signal, reasons=("signal_generated",)
        )
