"""PostgreSQL migration and audit tests using a disposable TEST_DATABASE_URL schema."""

import importlib.util
import os
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import cast
from uuid import uuid4

import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect, select, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.infrastructure.persistence.runtime_records import RuntimeComponentChangeRecord
from app.infrastructure.persistence.runtime_repository import RuntimeRepository

pytestmark = pytest.mark.asyncio


class RuntimeMigration(ModuleType):
    def upgrade(self) -> None: ...

    def downgrade(self) -> None: ...


@dataclass(frozen=True)
class RuntimeDatabase:
    sessions: async_sessionmaker[AsyncSession]
    engine: AsyncEngine
    migration: RuntimeMigration


def migration_module() -> RuntimeMigration:
    file_path = (
        Path(__file__).parents[1]
        / "migrations"
        / "versions"
        / ("0005_runtime_component_control.py")
    )
    spec = importlib.util.spec_from_file_location("runtime_component_migration", file_path)
    if spec is None or spec.loader is None:
        raise RuntimeError("runtime migration module could not be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return cast(RuntimeMigration, module)


def apply_migration(connection: Connection, operation: Callable[[], None]) -> None:
    context = MigrationContext.configure(connection)
    with Operations.context(context):
        operation()


@pytest_asyncio.fixture
async def runtime_database() -> AsyncIterator[RuntimeDatabase]:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is not set")
    schema = f"test_runtime_{uuid4().hex}"
    admin = create_async_engine(url)
    engine = create_async_engine(
        url,
        connect_args={"server_settings": {"timezone": "UTC", "search_path": schema}},
    )
    migration = migration_module()
    try:
        async with admin.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        async with engine.begin() as connection:
            await connection.run_sync(
                lambda sync_connection: apply_migration(sync_connection, migration.upgrade)
            )
        yield RuntimeDatabase(async_sessionmaker(engine, expire_on_commit=False), engine, migration)
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await admin.dispose()


async def test_migration_upgrade_repository_and_downgrade(
    runtime_database: RuntimeDatabase,
) -> None:
    repository = RuntimeRepository(runtime_database.sessions)
    assert await repository.load() == {}

    created, changed = await repository.set_enabled(
        "paper_trading", True, 0, "test-operator", "request-one", False
    )
    unchanged, changed_again = await repository.set_enabled(
        "paper_trading", True, created.version, "test-operator", "request-duplicate", False
    )
    disabled, changed_off = await repository.set_enabled(
        "paper_trading", False, created.version, "test-operator", "request-two", False
    )

    assert changed is True and changed_again is False and changed_off is True
    assert unchanged.version == created.version == 1
    assert disabled.version == 2
    assert created.updated_at is not None and created.updated_at.utcoffset() is not None
    async with runtime_database.sessions() as session:
        rows = list(
            (
                await session.scalars(
                    select(RuntimeComponentChangeRecord).order_by(
                        RuntimeComponentChangeRecord.version
                    )
                )
            ).all()
        )
    assert len(rows) == 2
    assert rows[0].old_enabled is None
    assert (rows[0].new_enabled, rows[0].version, rows[0].request_id) == (
        True,
        1,
        "request-one",
    )
    assert (rows[1].old_enabled, rows[1].new_enabled, rows[1].version) == (
        True,
        False,
        2,
    )
    assert all(row.changed_at.utcoffset() is not None for row in rows)

    async with runtime_database.engine.begin() as connection:
        await connection.run_sync(
            lambda sync_connection: apply_migration(
                sync_connection, runtime_database.migration.downgrade
            )
        )
        table_names = await connection.run_sync(
            lambda sync_connection: inspect(sync_connection).get_table_names()
        )
    assert "runtime_component_settings" not in table_names
    assert "runtime_component_changes" not in table_names
