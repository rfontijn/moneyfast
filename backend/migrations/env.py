import asyncio

from alembic import context
from sqlalchemy.engine import Connection

import app.infrastructure.persistence  # noqa: F401  # registers tables on Base.metadata
from app.core.config import load_settings
from app.core.logging import configure_logging
from app.infrastructure.database import Base, Database

settings = load_settings()
configure_logging(settings.log_level)
target_metadata = Base.metadata


def run_migrations_offline() -> None:
    context.configure(
        url=settings.database_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)

    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    # Schema changes may legitimately exceed the API's short per-statement timeout.
    database = Database(settings, command_timeout=None)
    try:
        async with database.engine.connect() as connection:
            await connection.run_sync(do_run_migrations)
    finally:
        await database.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_async_migrations())
