"""Operator-only paper commands; HTTP clients never supply financial inputs."""

import logging
import secrets
from collections.abc import Callable, Coroutine
from decimal import Decimal
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response, Security
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.routing import APIRoute
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict

from app.core.config import get_settings
from app.domain.market.values import AssetCode, UtcDatetime
from app.paper_trading.gateway import PaperGateway, StoredSignalNotFoundError
from app.paper_trading.inputs import PaperInputsUnavailableError, SignalKey
from app.paper_trading.models import PaperProposal, PaperProposalStatus, SimulatedFill
from app.paper_trading.service import (
    PaperAccountNotFoundError,
    PaperChronologyConflictError,
    PaperConflictError,
    PaperProposalNotFoundError,
)

logger = logging.getLogger(__name__)
bearer = HTTPBearer(auto_error=False, scheme_name="PaperOperator")
ERROR_TYPES = (
    StoredSignalNotFoundError,
    PaperAccountNotFoundError,
    PaperProposalNotFoundError,
    PaperConflictError,
    PaperChronologyConflictError,
    PaperInputsUnavailableError,
)


async def require_operator(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Security(bearer)],
) -> None:
    expected = get_settings(request).paper_trading_operator_token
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
) -> PaperGateway:
    gateway: PaperGateway = request.app.state.paper_gateway
    return gateway


Gateway = Annotated[PaperGateway, Depends(get_gateway)]


class PaperRuntimeRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        original_handler = super().get_route_handler()

        async def handler(request: Request) -> Response:
            if self.name in {"create_proposal", "approve_proposal"}:
                await require_operator(request, await bearer(request))
                controller = getattr(request.app.state, "runtime_controller", None)
                if controller is None or not controller.is_running("paper_trading"):
                    return JSONResponse(
                        {"detail": {"code": "paper_trading_paused"}},
                        status_code=409,
                        headers={"Cache-Control": "no-store"},
                    )
            return await original_handler(request)

        return handler


router = APIRouter(
    prefix="/api/v1/paper",
    tags=["paper"],
    route_class=PaperRuntimeRoute,
    responses={
        401: {"description": "Missing or invalid operator bearer token."},
        404: {"description": "Stored signal, proposal or account not found."},
        409: {
            "description": "Proposal ID conflict, account chronology conflict, "
            "or runtime paper-trading pause."
        },
        422: {"description": "Invalid input or rejected creation; stable reason codes."},
        503: {"description": "Trustworthy market inputs unavailable; no decision or mutation."},
    },
)


class CreateProposalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    proposal_id: UUID
    signal_key: SignalKey


class ProposalResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    proposal_id: UUID
    status: PaperProposalStatus
    instrument_id: UUID
    source: str
    quote_asset: str
    reference_entry_price: Decimal
    estimated_entry_fill: Decimal | None
    estimated_stop_fill: Decimal | None
    estimated_target_fill: Decimal | None
    quantity: Decimal | None
    stop_loss: Decimal
    take_profit: Decimal
    created_at: UtcDatetime
    updated_at: UtcDatetime
    quote_observed_at: UtcDatetime
    reasons: tuple[str, ...]
    fill: SimulatedFill | None

    @classmethod
    def of(cls, proposal: PaperProposal) -> "ProposalResponse":
        data = proposal.initial_input
        assessment = proposal.assessment
        return cls(
            proposal_id=proposal.proposal_id,
            status=proposal.status,
            instrument_id=data.instrument.id,
            source=data.signal.source,
            quote_asset=data.instrument.quote_asset,
            reference_entry_price=data.signal.reference_entry_price,
            estimated_entry_fill=assessment.estimated_entry_fill,
            estimated_stop_fill=assessment.estimated_stop_fill,
            estimated_target_fill=assessment.estimated_target_fill,
            quantity=assessment.quantity,
            stop_loss=data.signal.stop_loss,
            take_profit=data.signal.take_profit,
            created_at=proposal.created_at,
            updated_at=proposal.updated_at,
            quote_observed_at=data.ticker.timestamp,
            reasons=proposal.reasons,
            fill=proposal.fill,
        )


class AccountResponse(BaseModel):
    quote_asset: str
    cash: Decimal
    open_positions: int
    closed_positions: int
    realized_pnl: Decimal


@router.post(
    "/proposals",
    response_model=ProposalResponse,
    response_model_exclude_none=True,
    status_code=201,
    responses={200: {"description": "Existing proposal for the same signal key."}},
)
async def create_proposal(
    body: CreateProposalRequest, response: Response, gateway: Gateway
) -> ProposalResponse:
    result = await gateway.create(body.proposal_id, body.signal_key)
    if result.proposal is None:
        raise HTTPException(422, detail={"code": "creation_rejected", "reasons": result.reasons})
    response.status_code = 201 if result.created else 200
    return ProposalResponse.of(result.proposal)


@router.get(
    "/proposals/{proposal_id}",
    response_model=ProposalResponse,
    response_model_exclude_none=True,
)
async def get_proposal(proposal_id: UUID, gateway: Gateway) -> ProposalResponse:
    return ProposalResponse.of(await gateway.get(proposal_id))


async def _no_body(request: Request) -> None:
    if await request.body():
        raise HTTPException(422, detail={"code": "body_not_allowed"})


@router.post(
    "/proposals/{proposal_id}/approve",
    response_model=ProposalResponse,
    response_model_exclude_none=True,
)
async def approve_proposal(
    proposal_id: UUID, request: Request, gateway: Gateway
) -> ProposalResponse:
    await _no_body(request)
    return ProposalResponse.of(await gateway.approve(proposal_id))


@router.post(
    "/proposals/{proposal_id}/cancel",
    response_model=ProposalResponse,
    response_model_exclude_none=True,
)
async def cancel_proposal(
    proposal_id: UUID, request: Request, gateway: Gateway
) -> ProposalResponse:
    await _no_body(request)
    return ProposalResponse.of(await gateway.cancel(proposal_id))


@router.get("/accounts/{quote_asset}", response_model=AccountResponse)
async def get_account(quote_asset: AssetCode, gateway: Gateway) -> AccountResponse:
    summary = await gateway.service.get_account_summary(quote_asset)
    if summary is None:
        raise PaperAccountNotFoundError
    return AccountResponse(
        quote_asset=summary.account.quote_asset,
        cash=summary.account.cash,
        open_positions=len(summary.open_positions),
        closed_positions=len(summary.closed_positions),
        realized_pnl=summary.realized_pnl,
    )


async def paper_error(request: Request, exc: Exception) -> Response:
    if isinstance(exc, (StoredSignalNotFoundError, PaperProposalNotFoundError)):
        return JSONResponse({"detail": {"code": "not_found"}}, status_code=404)
    if isinstance(exc, PaperAccountNotFoundError):
        return JSONResponse({"detail": {"code": "account_not_found"}}, status_code=404)
    if isinstance(exc, (PaperConflictError, PaperChronologyConflictError)):
        return JSONResponse({"detail": {"code": "paper_conflict"}}, status_code=409)
    if isinstance(exc, PaperInputsUnavailableError):
        logger.warning(
            "Paper market inputs unavailable",
            extra={"event": "paper.inputs_unavailable"},
        )
        return JSONResponse({"detail": {"code": "market_inputs_unavailable"}}, status_code=503)
    raise exc


async def paper_validation_error(request: Request, exc: RequestValidationError) -> Response:
    return JSONResponse(
        {
            "detail": [
                {"loc": error["loc"], "type": error["type"], "msg": error["msg"]}
                for error in exc.errors()
            ]
        },
        status_code=422,
    )


async def internal_error(request: Request, exc: Exception) -> Response:
    logger.error(
        "Unhandled request failure",
        extra={"event": "request.failed", "error_type": type(exc).__name__},
    )
    headers = (
        {"Cache-Control": "no-store"}
        if is_paper_path(request)
        or request.url.path == "/api/v1/admin"
        or request.url.path.startswith("/api/v1/admin/")
        else {}
    )
    return PlainTextResponse("Internal Server Error", status_code=500, headers=headers)


def is_paper_path(request: Request) -> bool:
    path: str = request.scope.get("path", request.url.path)
    root_path: str = request.scope.get("root_path", "")
    if root_path and path.startswith(root_path):
        path = path[len(root_path) :] or "/"
    return path == "/api/v1/paper" or path.startswith("/api/v1/paper/")
