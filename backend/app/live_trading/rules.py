from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import ROUND_CEILING, Context, Decimal, Inexact, InvalidOperation, localcontext

from app.domain.market.values import UtcDatetime
from app.live_trading.limits import STOP_NOTIONAL_MARGIN
from app.live_trading.models import (
    AllocationReservation,
    EntryOrderSpec,
    FillSource,
    IncidentType,
    LiveAllocationPolicy,
    LiveApproval,
    LiveFill,
    LiveMarketTerms,
    LivePosition,
    LiveTradingState,
    OrderSnapshot,
    PositionStatus,
    ReconciliationIncident,
    ReservationStatus,
    TradingStatus,
)

ZERO = Decimal(0)
QUOTE_STEP = Decimal("0.01")


def accounting_context() -> Context:
    # Bounded inputs (38 digits, 18 decimals) leave ample headroom for exact products and sums.
    return Context(prec=160, traps=[Inexact, InvalidOperation])


def max_entry_cost(spec: EntryOrderSpec) -> Decimal:
    with localcontext(accounting_context()) as ctx:
        total = spec.amount * spec.limit_price * (1 + spec.max_taker_fee_rate)
        ctx.traps[Inexact] = False
        return total.quantize(QUOTE_STEP, rounding=ROUND_CEILING)


def allocated_quote(
    positions: Iterable[LivePosition], reservations: Iterable[AllocationReservation]
) -> Decimal:
    with localcontext(accounting_context()):
        cost = sum((p.cost_quote for p in positions if p.status != PositionStatus.CLOSED), ZERO)
        return cost + sum(
            (
                r.reserved_quote
                for r in reservations
                if r.status in {ReservationStatus.ACTIVE, ReservationStatus.HELD}
            ),
            ZERO,
        )


def available_quote(
    policy: LiveAllocationPolicy,
    positions: Iterable[LivePosition],
    reservations: Iterable[AllocationReservation],
) -> Decimal:
    with localcontext(accounting_context()):
        return policy.cap_quote - allocated_quote(positions, reservations)


def can_submit_entry(
    state: LiveTradingState,
    policy: LiveAllocationPolicy,
    open_incidents: Sequence[ReconciliationIncident],
    approval: LiveApproval,
    now: UtcDatetime,
    *,
    spec: EntryOrderSpec,
    allocated: Decimal,
) -> bool:
    with localcontext(accounting_context()):
        cost = max_entry_cost(spec)
        return (
            state.status == TradingStatus.ARMED
            and not open_incidents
            and approval.approved_at <= now < approval.expires_at
            and spec.market == approval.market
            and spec.amount == approval.amount
            and approval.stop_trigger < spec.limit_price <= approval.max_limit_price
            and cost <= approval.max_total_cost
            and ZERO <= allocated <= policy.cap_quote - cost
        )


@dataclass(frozen=True)
class FillDecision:
    write: LiveFill | None = None
    incident: IncidentType | None = None


def reconcile_fill(existing: LiveFill | None, incoming: LiveFill) -> FillDecision:
    if incoming.source == FillSource.WS_FILL:
        return FillDecision()
    if existing is None:
        return FillDecision(write=incoming)
    if (existing.market, existing.exchange_order_id, existing.fill_id) != (
        incoming.market,
        incoming.exchange_order_id,
        incoming.fill_id,
    ) or (existing.amount, existing.price, existing.taker, existing.executed_at) != (
        incoming.amount,
        incoming.price,
        incoming.taker,
        incoming.executed_at,
    ):
        return FillDecision(incident=IncidentType.FILL_CONFLICT)
    if not incoming.settled:
        return FillDecision()
    if not existing.settled:
        return FillDecision(
            write=existing.model_copy(
                update={"settled": True, "fee": incoming.fee, "fee_currency": incoming.fee_currency}
            )
        )
    if (existing.fee, existing.fee_currency) != (incoming.fee, incoming.fee_currency):
        return FillDecision(incident=IncidentType.FILL_CONFLICT)
    return FillDecision()


def order_totals_match(amount: Decimal, fills: Sequence[LiveFill], snapshot: OrderSnapshot) -> bool:
    with localcontext(accounting_context()):
        filled = sum((fill.amount for fill in fills), ZERO)
        if filled != snapshot.filled_amount or amount - filled != snapshot.amount_remaining:
            return False
        fees = sum((fill.fee or ZERO for fill in fills), ZERO)
        # A settled fill fixes its fee currency, also when the fee amount is zero.
        currencies = {fill.fee_currency for fill in fills if fill.settled}
        if currencies and currencies != {snapshot.fee_currency}:
            return False
        # A positive fee without a supported currency leaves the cost uncertain.
        supported = {snapshot.market.removesuffix("-EUR"), "EUR"}
        if (snapshot.fee_paid or ZERO) > ZERO and snapshot.fee_currency not in supported:
            return False
        if not all(fill.settled for fill in fills):
            if snapshot.fee_paid is None:
                return fees == ZERO
            return snapshot.fee_paid >= fees
        return (snapshot.fee_paid if fills else snapshot.fee_paid or ZERO) == fees


def reported_quote_fee_covered(
    fills: Sequence[LiveFill], snapshot: OrderSnapshot, max_taker_fee_rate: Decimal
) -> bool:
    """A reported EUR fee must fit in booked EUR fees plus the buffer of unsettled fills."""
    if snapshot.fee_currency != "EUR" or snapshot.fee_paid is None:
        return True
    with localcontext(accounting_context()):
        booked = sum(
            (fill.fee or ZERO for fill in fills if fill.settled and fill.fee_currency == "EUR"),
            ZERO,
        )
        buffer = sum(
            (fill.amount * fill.price * max_taker_fee_rate for fill in fills if not fill.settled),
            ZERO,
        )
        return snapshot.fee_paid <= booked + buffer


def protection_matches(net_base: Decimal, remaining_amounts: Sequence[Decimal]) -> bool:
    return net_base > ZERO and tuple(remaining_amounts) == (net_base,)


def is_step_multiple(value: Decimal, step: Decimal) -> bool:
    """Whether ``value`` is an exact whole multiple of ``step``. Never rounds."""
    with localcontext(accounting_context()):
        return value % step == ZERO


def fits_decimals(value: Decimal, decimals: int) -> bool:
    """Whether ``value`` has at most ``decimals`` decimals. Never rounds."""
    with localcontext(accounting_context()) as ctx:
        exponent = value.normalize(ctx).as_tuple().exponent
    return isinstance(exponent, int) and -exponent <= decimals


def _stop_problems(net_base: Decimal, trigger: Decimal, terms: LiveMarketTerms) -> list[str]:
    with localcontext(accounting_context()):
        problems = []
        if not terms.trading:
            problems.append("market_not_trading")
        if "stop_loss" not in terms.order_types:
            problems.append("stop_loss_not_supported")
        if not is_step_multiple(trigger, terms.tick_size):
            problems.append("stop_trigger_not_on_tick")
        if net_base < terms.min_base:
            problems.append("stop_below_min_base")
        if net_base * trigger < STOP_NOTIONAL_MARGIN * terms.min_quote:
            problems.append("stop_below_min_quote_margin")
        return problems


def entry_term_problems(
    approval: LiveApproval, spec: EntryOrderSpec, terms: LiveMarketTerms
) -> tuple[str, ...]:
    """Why the approved entry and its future stop cannot be placed exactly; empty when they can."""
    problems = entry_problems(
        market=spec.market,
        amount=spec.amount,
        limit_price=spec.limit_price,
        stop_trigger=approval.stop_trigger,
        max_taker_fee_rate=spec.max_taker_fee_rate,
        terms=terms,
    )
    if approval.market != spec.market and "market_mismatch" not in problems:
        problems = ("market_mismatch", *problems)
    return problems


def entry_problems(
    *,
    market: str,
    amount: Decimal,
    limit_price: Decimal,
    stop_trigger: Decimal,
    max_taker_fee_rate: Decimal,
    terms: LiveMarketTerms,
) -> tuple[str, ...]:
    """Why an entry with these terms and its future stop cannot be placed exactly.

    Nothing is rounded (B-03). The stop checks use the worst-case net base amount after a
    taker fee in the base asset (B-04).
    """
    with localcontext(accounting_context()):
        problems = []
        if terms.market != market:
            problems.append("market_mismatch")
        if "limit" not in terms.order_types:
            problems.append("limit_not_supported")
        if not is_step_multiple(limit_price, terms.tick_size):
            problems.append("limit_price_not_on_tick")
        if not fits_decimals(amount, terms.quantity_decimals):
            problems.append("amount_precision")
        if amount * limit_price < terms.min_quote:
            problems.append("entry_below_min_quote")
        worst_net = amount * (1 - max_taker_fee_rate)
        problems.extend(_stop_problems(worst_net, stop_trigger, terms))
        return tuple(dict.fromkeys(problems))


def stop_term_problems(
    net_base: Decimal, approval: LiveApproval, terms: LiveMarketTerms
) -> tuple[str, ...]:
    """Why the single stop cannot cover exactly ``net_base``; empty when it can (B-03/B-06)."""
    problems = []
    if terms.market != approval.market:
        problems.append("market_mismatch")
    if net_base <= ZERO:
        problems.append("no_position")
    elif not fits_decimals(net_base, terms.quantity_decimals):
        # Rounding would leave part of the position unprotected.
        problems.append("net_amount_not_representable")
    if net_base > approval.max_protect_base:
        problems.append("above_approved_protection")
    if net_base > ZERO:
        problems.extend(_stop_problems(net_base, approval.stop_trigger, terms))
    return tuple(dict.fromkeys(problems))
