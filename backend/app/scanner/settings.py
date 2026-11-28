"""Scanner configuration types and operational limits."""

from pydantic import BaseModel, ConfigDict

from app.domain.market.values import DataSourceId, InstrumentId

MAX_SCANNER_TARGETS = 20
SCAN_INTERVAL_SECONDS = 60
SCAN_DEADLINE_SECONDS = 30
RESULT_MAX_AGE_SECONDS = 120
MAX_CANDLE_AGE_SECONDS = 120
MAX_TRADE_EVENT_AGE_SECONDS = 120
MAX_TRADE_EVENT_FUTURE_SECONDS = 10
MAX_TRADE_RECEIPT_AGE_SECONDS = 120
SETTLEMENT_BUFFER_SECONDS = 2
SCANNER_VERSION = "1"


class ScannerWatchTarget(BaseModel):
    """An explicitly configured internal instrument and data source."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    instrument_id: InstrumentId
    source: DataSourceId
