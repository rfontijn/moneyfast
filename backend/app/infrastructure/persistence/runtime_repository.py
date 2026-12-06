"""Transactional persistence for runtime desired state and its audit trail."""

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.infrastructure.persistence.runtime_records import (
    RuntimeComponentChangeRecord,
    RuntimeComponentSettingRecord,
)


@dataclass(frozen=True, slots=True)
class PersistedRuntimeSetting:
    enabled: bool
    version: int
    updated_at: datetime | None
    updated_by: str | None


class RuntimeVersionConflict(Exception):
    def __init__(self, current: PersistedRuntimeSetting) -> None:
        super().__init__("runtime component version conflict")
        self.current = current


class RuntimeRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def load(self) -> dict[str, PersistedRuntimeSetting]:
        async with self._session_factory() as session:
            records = (await session.scalars(select(RuntimeComponentSettingRecord))).all()
        return {record.component_id: self._setting(record) for record in records}

    async def set_enabled(
        self,
        component_id: str,
        enabled: bool,
        expected_version: int,
        actor: str,
        request_id: str,
        default_enabled: bool,
    ) -> tuple[PersistedRuntimeSetting, bool]:
        async with self._session_factory() as session, session.begin():
            record = await session.get(
                RuntimeComponentSettingRecord, component_id, with_for_update=True
            )
            current = (
                self._setting(record)
                if record is not None
                else PersistedRuntimeSetting(default_enabled, 0, None, None)
            )
            if expected_version != current.version:
                raise RuntimeVersionConflict(current)
            if current.enabled == enabled:
                return current, False

            changed_at = datetime.now(UTC)
            new_version = current.version + 1
            old_enabled = None if record is None else current.enabled
            if record is None:
                record = RuntimeComponentSettingRecord(
                    component_id=component_id,
                    enabled=enabled,
                    version=new_version,
                    updated_at=changed_at,
                    updated_by=actor,
                )
                session.add(record)
            else:
                record.enabled = enabled
                record.version = new_version
                record.updated_at = changed_at
                record.updated_by = actor
            await session.flush()
            session.add(
                RuntimeComponentChangeRecord(
                    id=uuid4(),
                    component_id=component_id,
                    old_enabled=old_enabled,
                    new_enabled=enabled,
                    version=new_version,
                    actor=actor,
                    request_id=request_id,
                    changed_at=changed_at,
                )
            )
            return PersistedRuntimeSetting(enabled, new_version, changed_at, actor), True

    @staticmethod
    def _setting(record: RuntimeComponentSettingRecord) -> PersistedRuntimeSetting:
        return PersistedRuntimeSetting(
            enabled=record.enabled,
            version=record.version,
            updated_at=record.updated_at,
            updated_by=record.updated_by,
        )
