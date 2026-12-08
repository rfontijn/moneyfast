"""Operator-only live commands (TASK-025E1); HTTP clients never supply financial inputs.

Every route needs the separate live operator token. Responses are never cached. Domain
refusals map to stable codes here, so the live API does not depend on global handlers.
"""

import logging
import secrets
from collections.abc import Callable, Coroutine
from decimal import Decimal
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, Security
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict

from app.core.config import get_settings
from app.domain.market.values import UtcDatetime
from app.live_trading.execution import (
    LiveExecutionError,
    LiveSubmissionClosedError,
    SubmissionOutcome,
)
from app.live_trading.gateway import (
    LiveGateway,
    LiveInputsUnavailableError,
    LiveProposalStateError,
)
from app.live_trading.models import (
    ExchangeStatus,
    IncidentType,
    LiveOrder,
    OrderStatus,
    PositionOverview,
    PositionStatus,
    Reason,
    ReconciliationIncident,
    TradingStatus,
    TriggerReference,
)
from app.live_trading.proposals import LiveProposal, LiveProposalStatus
from app.live_trading.service import (
    LiveLedgerError,
    LiveProposalConflictError,
    LiveProposalNotFoundError,
)
from app.paper_trading.gateway import StoredSignalNotFoundError
from app.paper_trading.inputs import PaperInputsUnavailableError, SignalKey

logger = logging.getLogger(__name__)
bearer = HTTPBearer(auto_error=False, scheme_name="LiveOperator")
NO_STORE = {"Cache-Control": "no-store"}


async def require_operator(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Security(bearer)],
) -> None:
    expected = get_settings(request).live_trading_operator_token
    if (
        credentials is None
        or expected is None
        or not secrets.compare_digest(
            credentials.credentials.encode("utf-8"), expected.get_secret_value().encode("utf-8")
        )
    ):
        raise HTTPException(
            401, "Operator authentication required", headers={"WWW-Authenticate": "Bearer"}
        )


def get_gateway(
    request: Request, operator: Annotated[None, Depends(require_operator)]
) -> LiveGateway:
    gateway: LiveGateway = request.app.state.live_gateway
    return gateway


Gateway = Annotated[LiveGateway, Depends(get_gateway)]


def _error(status_code: int, code: str, **extra: object) -> JSONResponse:
    return JSONResponse(
        {"detail": {"code": code, **extra}}, status_code=status_code, headers=NO_STORE
    )


def live_error(exc: Exception) -> JSONResponse | None:
    """The stable response for a known live refusal; ``None`` for anything else."""
    if isinstance(exc, (StoredSignalNotFoundError, LiveProposalNotFoundError)):
        return _error(404, "not_found")
    if isinstance(exc, LiveProposalConflictError):
        return _error(409, "proposal_conflict")
    if isinstance(exc, LiveProposalStateError):
        return _error(409, exc.code)
    if isinstance(exc, LiveSubmissionClosedError):
        return _error(409, "live_submission_closed")
    if isinstance(exc, (LiveExecutionError, LiveLedgerError)):
        logger.warning(
            "Live command refused",
            extra={"event": "live.command_refused", "error_type": type(exc).__name__},
        )
        return _error(409, "live_refused", reason=str(exc))
    if isinstance(exc, (LiveInputsUnavailableError, PaperInputsUnavailableError)):
        logger.warning("Live market inputs unavailable", extra={"event": "live.inputs_unavailable"})
        return _error(503, "market_inputs_unavailable")
    return None


class LiveRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        original_handler = super().get_route_handler()

        async def handler(request: Request) -> Response:
            try:
                return await original_handler(request)
            except RequestValidationError as exc:
                return JSONResponse(
                    {
                        "detail": [
                            {"loc": error["loc"], "type": error["type"], "msg": error["msg"]}
                            for error in exc.errors()
                        ]
                    },
                    status_code=422,
                    headers=NO_STORE,
                )
            except Exception as exc:
                response = live_error(exc)
                if response is None:
                    raise
                return response

        return handler


router = APIRouter(
    prefix="/api/v1/live",
    tags=["live"],
    route_class=LiveRoute,
    dependencies=[Depends(require_operator)],
    responses={
        401: {"description": "Missing or invalid live operator bearer token."},
        404: {"description": "Stored signal, proposal or incident not found."},
        409: {
            "description": "Proposal conflict or state, closed submission gate, "
            "or a refusal by the live ledger or execution service."
        },
        422: {"description": "Invalid input or rejected creation; stable reason codes."},
        503: {"description": "Trustworthy market inputs unavailable; nothing was decided."},
    },
)


class CreateProposalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    proposal_id: UUID
    signal_key: SignalKey


class ReasonRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: Reason


class ProposalView(BaseModel):
    model_config = ConfigDict(frozen=True)

    proposal_id: UUID
    # ``expired`` is a pending proposal past its expiry; it can no longer be approved.
    status: str
    market: str
    amount: Decimal
    limit_price: Decimal
    max_total_cost: Decimal
    stop_trigger: Decimal
    trigger_reference: TriggerReference
    take_profit: Decimal
    max_taker_fee_rate: Decimal
    estimated_entry_fill: Decimal | None
    estimated_stop_fill: Decimal | None
    estimated_risk: Decimal | None
    estimated_reward: Decimal | None
    reward_risk_ratio: Decimal | None
    risk_evaluated_at: UtcDatetime
    created_at: UtcDatetime
    expires_at: UtcDatetime
    entry_id: UUID | None

    @classmethod
    def of(cls, proposal: LiveProposal, now: UtcDatetime) -> "ProposalView":
        terms, assessment = proposal.terms, proposal.assessment
        status = proposal.status.value
        if proposal.status is LiveProposalStatus.PENDING and now >= proposal.expires_at:
            status = "expired"
        return cls(
            proposal_id=proposal.id,
            status=status,
            market=terms.market,
            amount=terms.amount,
            limit_price=terms.limit_price,
            max_total_cost=terms.max_total_cost,
            stop_trigger=terms.stop_trigger,
            trigger_reference=terms.trigger_reference,
            take_profit=terms.take_profit,
            max_taker_fee_rate=terms.max_taker_fee_rate,
            estimated_entry_fill=assessment.estimated_entry_fill,
            estimated_stop_fill=assessment.estimated_stop_fill,
            estimated_risk=assessment.estimated_risk,
            estimated_reward=assessment.estimated_reward,
            reward_risk_ratio=assessment.reward_risk_ratio,
            risk_evaluated_at=proposal.risk_evaluated_at,
            created_at=proposal.created_at,
            expires_at=proposal.expires_at,
            entry_id=proposal.entry_id,
        )


class SubmissionView(BaseModel):
    outcome: SubmissionOutcome
    order_id: UUID | None
    problems: tuple[str, ...]


class ApprovalView(BaseModel):
    proposal: ProposalView
    submission: SubmissionView


class StateView(BaseModel):
    status: TradingStatus
    block_reasons: tuple[IncidentType, ...]
    cap_quote: Decimal | None
    submission_open: bool


class IncidentView(BaseModel):
    id: UUID
    kind: IncidentType
    order_id: UUID | None
    fill_id: str | None
    description: str
    opened_at: UtcDatetime
    resolved_at: UtcDatetime | None
    resolution_reason: str | None

    @classmethod
    def of(cls, incident: ReconciliationIncident) -> "IncidentView":
        return cls.model_validate(incident.model_dump(exclude={"severity"}))


class StopView(BaseModel):
    order_id: UUID
    status: OrderStatus
    exchange_status: ExchangeStatus | None
    amount: Decimal
    trigger_price: Decimal | None

    @classmethod
    def of(cls, stop: LiveOrder) -> "StopView":
        return cls(
            order_id=stop.id,
            status=stop.status,
            exchange_status=stop.exchange_status,
            amount=stop.amount,
            trigger_price=stop.trigger_price,
        )


class PositionView(BaseModel):
    entry_id: UUID
    market: str
    status: PositionStatus
    net_base: Decimal
    cost_quote: Decimal
    protected_base: Decimal
    entry_status: OrderStatus
    entry_exchange_status: ExchangeStatus | None
    opened_at: UtcDatetime
    approved_at: UtcDatetime | None
    stop_trigger: Decimal | None
    take_profit: Decimal | None
    protection_deadline: UtcDatetime | None
    stop: StopView | None
    # An open position that never got its stop by the deadline (or has no deadline at all).
    protection_overdue: bool

    @classmethod
    def of(cls, item: PositionOverview, now: UtcDatetime) -> "PositionView":
        entry, position, approval = item.entry, item.position, item.approval
        deadline = None if approval is None else approval.protection_deadline
        unprotected = (
            item.stop is None
            and position.net_base > 0
            and position.status is not PositionStatus.CLOSED
        )
        return cls(
            entry_id=entry.id,
            market=entry.market,
            status=position.status,
            net_base=position.net_base,
            cost_quote=position.cost_quote,
            protected_base=position.protected_base,
            entry_status=entry.status,
            entry_exchange_status=entry.exchange_status,
            opened_at=entry.created_at,
            approved_at=None if approval is None else approval.approved_at,
            stop_trigger=None if approval is None else approval.stop_trigger,
            take_profit=None if approval is None else approval.take_profit,
            protection_deadline=deadline,
            stop=None if item.stop is None else StopView.of(item.stop),
            protection_overdue=unprotected and (deadline is None or now >= deadline),
        )


async def _no_body(request: Request) -> None:
    if await request.body():
        raise HTTPException(422, detail={"code": "body_not_allowed"})


@router.post(
    "/proposals",
    response_model=ProposalView,
    status_code=201,
    responses={200: {"description": "Existing proposal for the same ID and signal key."}},
)
async def create_proposal(
    body: CreateProposalRequest, response: Response, gateway: Gateway
) -> ProposalView:
    result = await gateway.create(body.proposal_id, body.signal_key)
    if result.proposal is None:
        raise HTTPException(422, detail={"code": "creation_rejected", "reasons": result.reasons})
    response.status_code = 201 if result.created else 200
    return ProposalView.of(result.proposal, gateway.now())


@router.get("/proposals", response_model=list[ProposalView])
async def list_proposals(
    gateway: Gateway, pending_only: Annotated[bool, Query()] = True
) -> list[ProposalView]:
    """The newest proposals; pending ones include those that expired since."""
    now = gateway.now()
    return [
        ProposalView.of(item, now) for item in await gateway.proposals(pending_only=pending_only)
    ]


@router.get("/proposals/{proposal_id}", response_model=ProposalView)
async def get_proposal(proposal_id: UUID, gateway: Gateway) -> ProposalView:
    return ProposalView.of(await gateway.get(proposal_id), gateway.now())


@router.post("/proposals/{proposal_id}/approve", response_model=ApprovalView)
async def approve_proposal(proposal_id: UUID, request: Request, gateway: Gateway) -> ApprovalView:
    await _no_body(request)
    result = await gateway.approve(proposal_id)
    submission = result.submission
    return ApprovalView(
        proposal=ProposalView.of(result.proposal, gateway.now()),
        submission=SubmissionView(
            outcome=submission.outcome, order_id=submission.order_id, problems=submission.problems
        ),
    )


@router.post("/proposals/{proposal_id}/cancel", response_model=ProposalView)
async def cancel_proposal(proposal_id: UUID, request: Request, gateway: Gateway) -> ProposalView:
    await _no_body(request)
    return ProposalView.of(await gateway.cancel(proposal_id), gateway.now())


@router.get("/state", response_model=StateView)
async def get_state(gateway: Gateway) -> StateView:
    status = await gateway.status()
    return StateView(
        status=status.state.status,
        block_reasons=status.state.block_reasons,
        cap_quote=status.cap_quote,
        submission_open=status.submission_open,
    )


@router.post("/arm", response_model=StateView)
async def arm(request: Request, gateway: Gateway) -> StateView:
    await _no_body(request)
    await gateway.arm()
    return await get_state(gateway)


@router.post("/disable", response_model=StateView)
async def disable(request: Request, gateway: Gateway) -> StateView:
    """Emergency stop: no new entries. Never cancels, sells or removes the protective stop."""
    await _no_body(request)
    await gateway.disable()
    return await get_state(gateway)


@router.get("/positions", response_model=list[PositionView])
async def list_positions(
    gateway: Gateway, open_only: Annotated[bool, Query()] = True
) -> list[PositionView]:
    """Read only: the newest positions with their protective stop and protection deadline."""
    now = gateway.now()
    return [PositionView.of(item, now) for item in await gateway.positions(open_only=open_only)]


@router.get("/incidents", response_model=list[IncidentView])
async def list_incidents(
    gateway: Gateway, open_only: Annotated[bool, Query()] = True
) -> list[IncidentView]:
    return [IncidentView.of(item) for item in await gateway.incidents(open_only=open_only)]


@router.post("/incidents/{incident_id}/resolve", status_code=204)
async def resolve_incident(incident_id: UUID, body: ReasonRequest, gateway: Gateway) -> Response:
    await gateway.resolve_incident(incident_id, body.reason)
    return Response(status_code=204)


@router.post("/orders/{order_id}/release-unknown", status_code=204)
async def release_unknown(order_id: UUID, body: ReasonRequest, gateway: Gateway) -> Response:
    """Release an unknown order after checking Bitvavo order history and balance (B-08)."""
    await gateway.release_unknown(order_id, body.reason)
    return Response(status_code=204)


def is_live_path(request: Request) -> bool:
    path: str = request.scope.get("path", request.url.path)
    root_path: str = request.scope.get("root_path", "")
    if root_path and path.startswith(root_path):
        path = path[len(root_path) :] or "/"
    return path == "/api/v1/live" or path.startswith("/api/v1/live/")
