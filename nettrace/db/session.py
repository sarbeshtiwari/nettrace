"""Async database engine and session management.

The engine is created once per process and shared. ``pool_pre_ping`` is on because workers
hold connections across long investigations, and a connection that a database restart
silently killed would otherwise fail on first use rather than being replaced.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import lru_cache

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from nettrace.config import get_settings


@lru_cache(maxsize=1)
def get_engine() -> AsyncEngine:
    """The process-wide async engine."""
    settings = get_settings()
    return create_async_engine(
        str(settings.database_url),
        pool_pre_ping=True,
        pool_size=10,
        max_overflow=5,
        future=True,
    )


@lru_cache(maxsize=1)
def get_session_factory() -> async_sessionmaker[AsyncSession]:
    """The process-wide session factory.

    ``expire_on_commit`` is off so that attributes remain readable after a commit without
    triggering a refresh - important inside request handlers that commit and then serialise
    the same object.
    """
    return async_sessionmaker(
        bind=get_engine(),
        expire_on_commit=False,
        autoflush=False,
    )


@asynccontextmanager
async def session_scope() -> AsyncIterator[AsyncSession]:
    """A transactional session: commits on success, rolls back on any exception.

    The rollback is unconditional rather than filtered by exception type. A half-applied
    context patch is worse than no patch, so anything that escapes aborts the transaction.
    """
    factory = get_session_factory()
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def get_session() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency yielding a transactional session."""
    async with session_scope() as session:
        yield session


async def dispose_engine() -> None:
    """Close all pooled connections. Called on application shutdown."""
    engine = get_engine()
    await engine.dispose()
