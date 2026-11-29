"""Read-only scanner lifecycle and latest run."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status

from app.scanner.models import ScannerResults, ScannerStatus
from app.scanner.runtime import ScannerRuntime, get_scanner

router = APIRouter(prefix="/scanner")


def latest_scanner_results(scanner: ScannerRuntime) -> ScannerResults:
    """Latest scanner results, or ``503`` with the scanner's explicit unavailability code."""
    if not scanner.enabled:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, detail={"code": "scanner_disabled"}
        )
    results = scanner.results()
    if results is None:
        code = "last_scan_failed" if scanner.status().last_error else "no_scan_available"
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail={"code": code})
    return results


@router.get("/status", response_model=ScannerStatus, summary="Market scanner status")
async def scanner_status(
    scanner: Annotated[ScannerRuntime, Depends(get_scanner)],
) -> ScannerStatus:
    return scanner.status()


@router.get(
    "/results",
    response_model=ScannerResults,
    summary="Latest market scan",
    responses={
        503: {
            "description": "Scanner is disabled, has not finished a run, or its last run failed"
            " before a result could be recorded."
        }
    },
)
async def scanner_results(
    scanner: Annotated[ScannerRuntime, Depends(get_scanner)],
) -> ScannerResults:
    return latest_scanner_results(scanner)
