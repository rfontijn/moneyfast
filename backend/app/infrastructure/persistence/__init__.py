"""SQLAlchemy persistence for market data, signals and paper trading."""

from app.infrastructure.persistence.backfill_records import CandleBackfillJobRecord
from app.infrastructure.persistence.backfill_repository import BackfillRepository
from app.infrastructure.persistence.backtest_records import BacktestJobRecord
from app.infrastructure.persistence.backtest_repository import BacktestRepository
from app.infrastructure.persistence.live_records import LiveStateRecord
from app.infrastructure.persistence.market_records import (
    InstrumentProviderMappingRecord,
    InstrumentRecord,
    OHLCVCandleRecord,
)
from app.infrastructure.persistence.market_repository import (
    CandleInsertResult,
    CandleRepository,
    InstrumentRepository,
)
from app.infrastructure.persistence.paper_records import (
    PaperAccountRecord,
    PaperPositionRecord,
    PaperProposalRecord,
)
from app.infrastructure.persistence.paper_repository import PaperRepository
from app.infrastructure.persistence.runtime_records import (
    RuntimeComponentChangeRecord,
    RuntimeComponentSettingRecord,
)
from app.infrastructure.persistence.runtime_repository import RuntimeRepository
from app.infrastructure.persistence.signal_records import SignalRecord
from app.infrastructure.persistence.signal_repository import SignalInsertResult, SignalRepository

__all__ = [
    "BacktestJobRecord",
    "BacktestRepository",
    "CandleInsertResult",
    "CandleBackfillJobRecord",
    "BackfillRepository",
    "CandleRepository",
    "InstrumentProviderMappingRecord",
    "InstrumentRecord",
    "InstrumentRepository",
    "LiveStateRecord",
    "OHLCVCandleRecord",
    "PaperAccountRecord",
    "PaperPositionRecord",
    "PaperProposalRecord",
    "PaperRepository",
    "RuntimeComponentChangeRecord",
    "RuntimeComponentSettingRecord",
    "RuntimeRepository",
    "SignalInsertResult",
    "SignalRecord",
    "SignalRepository",
]
