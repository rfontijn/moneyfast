"""Read-only latest signals derived from the latest scanner results."""

from typing import Annotated

from fastapi import APIRouter, Depends, Response

from app.api.v1.scanner import latest_scanner_results
from app.scanner.runtime import ScannerRuntime, get_scanner
from app.signals import SignalEngine
from app.signals.latest import LatestSignals, build_latest_signals
from app.strategies import EmaTrendRsiStrategy

router = APIRouter(prefix="/signals")

_STRATEGY = EmaTrendRsiStrategy()
_ENGINE = SignalEngine()


@router.get(
    "/latest",
    response_model=LatestSignals,
    summary="Latest signals for current scanner targets",
    responses={
        503: {
            "description": "Scanner is disabled, has not finished a run, or its last run failed"
            " before a result could be recorded."
        }
    },
)
async def latest_signals(
    scanner: Annotated[ScannerRuntime, Depends(get_scanner)],
) -> Response:
    latest = build_latest_signals(latest_scanner_results(scanner), _STRATEGY, _ENGINE)
    # Serialized directly: re-validating the response against the declared base
    # StrategyConfig would reject the strategy-specific configuration fields.
    return Response(content=latest.model_dump_json(), media_type="application/json")
