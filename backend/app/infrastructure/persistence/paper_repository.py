"""Repository mapping paper accounts, proposals and positions to SQLAlchemy records.

The repository flushes but never commits; callers own the transaction and the lock order.
"""

import json
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.market import TradeSide
from app.domain.market.values import DomainModel
from app.infrastructure.persistence.paper_records import (
    PaperAccountRecord,
    PaperPositionRecord,
    PaperProposalRecord,
)
from app.paper_trading import (
    PaperAccount,
    PaperLedgerError,
    PaperPosition,
    PaperProposal,
    PaperProposalStatus,
)
from app.paper_trading.closing import PaperCloseRequest, PaperPositionStatus
from app.risk import RiskAssessmentInput
from app.strategies.registry import config_type_for


def _revalidated[Model: DomainModel](model: Model, **changes: Any) -> Model:
    """Fully validate a copy of ``model`` with ``changes``; never bypasses validation."""
    values = {name: getattr(model, name) for name in type(model).model_fields}
    return type(model).model_validate(values | changes)


def _without_strategy_config(data: dict[str, Any]) -> dict[str, Any]:
    # The signal field is typed with the configuration base class; the concrete,
    # registered configuration type is restored afterwards.
    return data | {"signal": data["signal"] | {"strategy_config": {}}}


def _decode_input(data: dict[str, Any]) -> RiskAssessmentInput:
    signal_data = data["signal"]
    config_type = config_type_for(signal_data["strategy_id"], signal_data["strategy_version"])
    # JSON validation accepts the stored decimal strings under strict mode.
    config = config_type.model_validate_json(json.dumps(signal_data["strategy_config"]))
    placeholder = RiskAssessmentInput.model_validate_json(
        json.dumps(_without_strategy_config(data))
    )
    signal = _revalidated(placeholder.signal, strategy_config=config)
    return _revalidated(placeholder, signal=signal)


def _fill_without_side(fill: dict[str, Any] | None) -> dict[str, Any] | None:
    # The literal BUY side is checked here and restored by its model default, so decoding
    # does not depend on strict JSON matching of enum-valued literals.
    if fill is None:
        return None
    if fill.get("side") != TradeSide.BUY.value:
        raise PaperLedgerError("stored fill is not a paper BUY")
    return {name: value for name, value in fill.items() if name != "side"}


def decode_proposal(snapshot: dict[str, Any]) -> PaperProposal:
    """Fully validated proposal from its stored JSON snapshot."""
    initial_data = snapshot["initial_input"]
    approval_data = snapshot.get("approval_input")
    approval_input: RiskAssessmentInput | None = None
    replaced: dict[str, dict[str, Any] | None] = {
        "initial_input": _without_strategy_config(initial_data),
        "approval_input": None,
        "fill": _fill_without_side(snapshot.get("fill")),
    }
    if approval_data is not None:
        approval_input = _decode_input(approval_data)
        replaced["approval_input"] = _without_strategy_config(approval_data)
    placeholder = PaperProposal.model_validate_json(json.dumps(snapshot | replaced))
    return _revalidated(
        placeholder,
        initial_input=_decode_input(initial_data),
        approval_input=approval_input,
    )


def encode_proposal(proposal: PaperProposal) -> dict[str, Any]:
    return proposal.model_dump(mode="json")


def _to_account(record: PaperAccountRecord) -> PaperAccount:
    return PaperAccount(
        quote_asset=record.quote_asset,
        initial_cash=record.initial_cash,
        cash=record.cash,
        opened_at=record.opened_at,
        last_activity_at=record.last_activity_at,
    )


def _to_proposal(record: PaperProposalRecord) -> PaperProposal:
    proposal = decode_proposal(record.snapshot)
    data = proposal.initial_input
    if (
        proposal.proposal_id != record.proposal_id
        or proposal.status.value != record.status
        or data.instrument.quote_asset != record.quote_asset
        or data.instrument.id != record.instrument_id
        or data.signal.source != record.source
        or proposal.created_at != record.created_at
        or proposal.updated_at != record.updated_at
    ):
        raise PaperLedgerError("stored proposal columns do not match its snapshot")
    return proposal


def _to_position(record: PaperPositionRecord) -> PaperPosition:
    fields = {
        name: getattr(record, name)
        for name in PaperPosition.model_fields
        if name != "close_request"
    }
    try:
        fields["status"] = PaperPositionStatus(record.status)
        close_request = (
            None
            if record.close_snapshot is None
            else PaperCloseRequest.model_validate_json(json.dumps(record.close_snapshot))
        )
        return PaperPosition.model_validate(fields | {"close_request": close_request})
    except ValueError as exc:
        raise PaperLedgerError("stored position columns do not match its close snapshot") from exc


class PaperRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add_account(self, account: PaperAccount) -> bool:
        """Insert the account unless its quote asset exists; return whether it was inserted."""
        statement = (
            insert(PaperAccountRecord)
            .values(account.model_dump())
            .on_conflict_do_nothing(index_elements=[PaperAccountRecord.quote_asset])
            .returning(PaperAccountRecord.quote_asset)
        )
        return (await self._session.scalar(statement)) is not None

    async def get_account(self, quote_asset: str, *, lock: bool = False) -> PaperAccount | None:
        statement = select(PaperAccountRecord).where(PaperAccountRecord.quote_asset == quote_asset)
        if lock:
            statement = statement.with_for_update().execution_options(populate_existing=True)
        record = await self._session.scalar(statement)
        return None if record is None else _to_account(record)

    async def set_cash(self, account: PaperAccount) -> None:
        updated = await self._session.scalar(
            update(PaperAccountRecord)
            .where(
                PaperAccountRecord.quote_asset == account.quote_asset,
                PaperAccountRecord.last_activity_at <= account.last_activity_at,
            )
            .values(cash=account.cash, last_activity_at=account.last_activity_at)
            .returning(PaperAccountRecord.quote_asset)
        )
        if updated is None:
            raise PaperLedgerError("paper account was not updated monotonically")

    async def set_activity(self, account: PaperAccount) -> None:
        updated = await self._session.scalar(
            update(PaperAccountRecord)
            .where(
                PaperAccountRecord.quote_asset == account.quote_asset,
                PaperAccountRecord.last_activity_at <= account.last_activity_at,
            )
            .values(last_activity_at=account.last_activity_at)
            .returning(PaperAccountRecord.quote_asset)
        )
        if updated is None:
            raise PaperLedgerError("paper account activity was not updated monotonically")

    async def proposal_quote_asset(self, proposal_id: UUID) -> str | None:
        """Quote asset of a stored proposal; immutable, so it is read without a lock."""
        return await self._session.scalar(
            select(PaperProposalRecord.quote_asset).where(
                PaperProposalRecord.proposal_id == proposal_id
            )
        )

    async def get_proposal(self, proposal_id: UUID, *, lock: bool = False) -> PaperProposal | None:
        statement = select(PaperProposalRecord).where(
            PaperProposalRecord.proposal_id == proposal_id
        )
        if lock:
            statement = statement.with_for_update().execution_options(populate_existing=True)
        record = await self._session.scalar(statement)
        return None if record is None else _to_proposal(record)

    async def add_proposal(self, proposal: PaperProposal) -> bool:
        """Insert a pending proposal; return False if its ID was concurrently inserted."""
        if proposal.status is not PaperProposalStatus.PENDING:
            raise ValueError("only a pending proposal is inserted")
        data = proposal.initial_input
        statement = (
            insert(PaperProposalRecord)
            .values(
                proposal_id=proposal.proposal_id,
                quote_asset=data.instrument.quote_asset,
                instrument_id=data.instrument.id,
                source=data.signal.source,
                status=proposal.status.value,
                created_at=proposal.created_at,
                updated_at=proposal.updated_at,
                snapshot=encode_proposal(proposal),
            )
            .on_conflict_do_nothing(index_elements=[PaperProposalRecord.proposal_id])
            .returning(PaperProposalRecord.proposal_id)
        )
        return (await self._session.scalar(statement)) is not None

    async def finalize_proposal(self, proposal: PaperProposal) -> None:
        """Store a terminal state; only a stored pending proposal can be finalized."""
        if proposal.status is PaperProposalStatus.PENDING:
            raise ValueError("a finalized proposal is not pending")
        updated = await self._session.scalar(
            update(PaperProposalRecord)
            .where(
                PaperProposalRecord.proposal_id == proposal.proposal_id,
                PaperProposalRecord.status == PaperProposalStatus.PENDING.value,
            )
            .values(
                status=proposal.status.value,
                updated_at=proposal.updated_at,
                snapshot=encode_proposal(proposal),
            )
            .returning(PaperProposalRecord.proposal_id)
        )
        if updated is None:
            raise PaperLedgerError("only a stored pending proposal can be finalized")

    async def add_position(self, position: PaperPosition) -> None:
        if position.status is not PaperPositionStatus.OPEN:
            raise ValueError("only an open position is inserted")
        await self._session.execute(
            insert(PaperPositionRecord).values(
                position.model_dump(exclude={"close_request"}) | {"close_snapshot": None}
            )
        )

    async def get_position(self, proposal_id: UUID, *, lock: bool = False) -> PaperPosition | None:
        statement = select(PaperPositionRecord).where(
            PaperPositionRecord.proposal_id == proposal_id
        )
        if lock:
            statement = statement.with_for_update().execution_options(populate_existing=True)
        record = await self._session.scalar(statement)
        return None if record is None else _to_position(record)

    async def list_positions(self, quote_asset: str) -> list[PaperPosition]:
        """Open positions of the account, ordered by fill time and proposal id."""
        statement = (
            select(PaperPositionRecord)
            .where(
                PaperPositionRecord.quote_asset == quote_asset,
                PaperPositionRecord.status == PaperPositionStatus.OPEN.value,
            )
            .order_by(PaperPositionRecord.filled_at, PaperPositionRecord.proposal_id)
        )
        return [_to_position(record) for record in await self._session.scalars(statement)]

    async def list_position_history(self, quote_asset: str) -> list[PaperPosition]:
        statement = (
            select(PaperPositionRecord)
            .where(PaperPositionRecord.quote_asset == quote_asset)
            .order_by(PaperPositionRecord.filled_at, PaperPositionRecord.proposal_id)
        )
        return [_to_position(record) for record in await self._session.scalars(statement)]

    async def last_close_observation(
        self, quote_asset: str, instrument_id: UUID, source: str
    ) -> datetime | None:
        return await self._session.scalar(
            select(func.max(PaperPositionRecord.price_observed_at)).where(
                PaperPositionRecord.quote_asset == quote_asset,
                PaperPositionRecord.instrument_id == instrument_id,
                PaperPositionRecord.source == source,
                PaperPositionRecord.status == PaperPositionStatus.CLOSED.value,
            )
        )

    async def position_for_close_id(self, close_id: UUID) -> UUID | None:
        return await self._session.scalar(
            select(PaperPositionRecord.proposal_id).where(PaperPositionRecord.close_id == close_id)
        )

    async def close_position(self, position: PaperPosition) -> None:
        if position.status is not PaperPositionStatus.CLOSED or position.close_request is None:
            raise ValueError("only a closed position is persisted by close_position")
        values = position.model_dump(exclude={"close_request"})
        values["close_snapshot"] = position.close_request.model_dump(mode="json")
        updated = await self._session.scalar(
            update(PaperPositionRecord)
            .where(
                PaperPositionRecord.proposal_id == position.proposal_id,
                PaperPositionRecord.status == PaperPositionStatus.OPEN.value,
            )
            .values(**values)
            .returning(PaperPositionRecord.proposal_id)
        )
        if updated is None:
            raise PaperLedgerError("only an open stored position can be closed")
