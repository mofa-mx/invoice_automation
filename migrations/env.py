"""Alembic migration environment configured for PostgreSQL via psycopg 3."""

from __future__ import annotations

import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = None


def _normalize_sqlalchemy_url(raw_url: str) -> str:
    """Ensure standard postgresql:// URLs use the psycopg v3 SQLAlchemy dialect."""
    if raw_url.startswith("postgres://"):
        return "postgresql+psycopg://" + raw_url[len("postgres://") :]
    if raw_url.startswith("postgresql://"):
        return "postgresql+psycopg://" + raw_url[len("postgresql://") :]
    return raw_url


def _get_database_url() -> str:
    env_url = os.getenv("MIGRATOR_DATABASE_URL") or os.getenv("DATABASE_URL")
    if env_url:
        return _normalize_sqlalchemy_url(env_url)
    ini_url = config.get_main_option("sqlalchemy.url") or ""
    return _normalize_sqlalchemy_url(ini_url)


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode without requiring a live DB connection."""
    url = _get_database_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode using a SQLAlchemy psycopg 3 engine."""
    section = config.get_section(config.config_ini_section, {})
    section["sqlalchemy.url"] = _get_database_url()

    connectable = engine_from_config(
        section,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
