"""配置 Alembic 在线迁移与离线 SQL 生成。"""

from __future__ import annotations

import asyncio
import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy import text as sa_text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

import tomori.models  # noqa: F401
from tomori.db.base import Base
from tomori.db.session import async_engine_url
from tomori.settings import get_settings

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# Interpret the config file for Python logging.
# This line sets up loggers basically.
if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

# Inject database URL dynamically (keeps secrets out of alembic.ini).
# Respect programmatic overrides first, then DATABASE_URL env var, then Settings.
database_url = (
    config.get_main_option("sqlalchemy.url")
    or os.environ.get("DATABASE_URL")
    or get_settings().database_url
)
config.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))

# add your model's MetaData object here
# for 'autogenerate' support
target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well.  By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.

    """
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        compare_server_default=True,
        transaction_per_migration=True,
    )

    context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    """Configure migration context on a synchronous connection bridge."""
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        compare_server_default=True,
        transaction_per_migration=True,
    )

    context.run_migrations()


async def run_async_migrations() -> None:
    """Create an async Engine and run migrations via connection.run_sync."""
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        url=async_engine_url(database_url),
        poolclass=pool.NullPool,
    )

    try:
        async with connectable.connect() as connection:
            # Serialize concurrent migration runs across processes (e.g. a
            # manual CLI run racing the Compose init service). Session-level
            # lock survives transaction_per_migration commits and releases
            # when this connection closes.
            await connection.execute(
                sa_text("SELECT pg_advisory_lock(hashtext('tomori:alembic'))")
            )
            # The lock SELECT autobegins a transaction; commit it so Alembic
            # configures a non-transactional connection and
            # transaction_per_migration owns _transaction tracking (autocommit
            # blocks inside migrations assert on it). Session-level advisory
            # locks are unaffected by commits.
            if connection.in_transaction():
                await connection.commit()
            await connection.run_sync(do_run_migrations)
    finally:
        await connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
