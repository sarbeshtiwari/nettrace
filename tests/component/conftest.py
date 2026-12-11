"""Database fixtures for component tests.

Tests run against real PostgreSQL rather than SQLite or a mock. The behaviour under test is
specifically PostgreSQL behaviour - ``SELECT ... FOR UPDATE`` row locking, a composite
primary key refusing a duplicate version, JSONB round-tripping, check constraints - and
none of that is exercised by a substitute.

Each test gets its own engine and a session wrapped in a transaction that is rolled back
afterwards, so tests neither see each other's rows nor leave anything behind.

The engine is function-scoped on purpose. A session-scoped async engine would need a
session-scoped event loop, and the asyncpg connections it opened would then belong to a
different loop than the function-scoped tests using them. Reachability is probed once
through a synchronous driver instead, so the common case - no database running - still costs
one connection attempt rather than one per test.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
import sqlalchemy
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from nettrace.config import get_settings
from nettrace.db.models import Investigation, InvestigationStatus
from nettrace.db.session import dispose_engine, get_engine, get_session_factory

#: Reason reported when the suite skips database tests.
NO_DATABASE = "no PostgreSQL reachable; start it with `make up && make migrate`"

#: Cached result of the reachability probe: None until probed, then a reason or an empty
#: string. Module-level rather than a fixture so it survives across fixture scopes.
_probe_result: str | None = None


def _database_unavailable_reason() -> str:
    """Return why the database is unusable, or an empty string if it is fine.

    Checks that migrations have been applied as well as that the server answers: a reachable
    database with no ``context_versions`` table would fail every test with a confusing
    ``UndefinedTable`` rather than a clear skip.
    """
    global _probe_result
    if _probe_result is not None:
        return _probe_result

    settings = get_settings()
    # NullPool and an unconditional dispose, because this engine must leave nothing behind.
    # A pooled connection surviving the probe is collected later, and with warnings as
    # errors that ResourceWarning fails whichever unrelated test happens to trigger the
    # garbage collector - a flake that looks like a bug in the test it lands on.
    engine = sqlalchemy.create_engine(
        str(settings.alembic_database_url),
        poolclass=sqlalchemy.pool.NullPool,
    )
    try:
        with engine.connect() as connection:
            tables = sqlalchemy.inspect(connection).get_table_names()
    except Exception as exc:  # noqa: BLE001 - any connection failure means "no database"
        _probe_result = f"{NO_DATABASE} ({exc.__class__.__name__})"
        return _probe_result
    finally:
        engine.dispose()

    missing = {"investigations", "context_versions"} - set(tables)
    _probe_result = f"migrations not applied, missing {sorted(missing)}" if missing else ""
    return _probe_result


@pytest_asyncio.fixture(autouse=True)
async def reset_process_engine() -> AsyncIterator[None]:
    """Dispose the process-wide engine after every test.

    The worker reaches the database through ``session_scope``, which uses a cached
    process-wide engine. pytest-asyncio gives each test its own event loop, so a connection
    pooled during one test belongs to a loop that is closed by the time the next test - or
    the garbage collector - touches it, and asyncpg then raises "Event loop is closed" from
    somewhere unrelated to whatever is actually being tested.

    Disposing and clearing the caches makes each test start with no inherited connections.
    """
    yield
    await dispose_engine()
    get_engine.cache_clear()
    get_session_factory.cache_clear()


@pytest.fixture(scope="session")
def require_database() -> None:
    """Skip the test unless a migrated database is reachable."""
    reason = _database_unavailable_reason()
    if reason:
        pytest.skip(reason)


@pytest_asyncio.fixture
async def db_engine(require_database: None) -> AsyncIterator[AsyncEngine]:
    """An async engine for one test."""
    engine = create_async_engine(str(get_settings().database_url), pool_pre_ping=True)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def db_session(db_engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    """A session inside a transaction that is always rolled back.

    The session is bound to an open connection with an outer transaction already begun, and
    ``join_transaction_mode="create_savepoint"`` means code under test that commits takes a
    savepoint rather than committing for real. Everything is undone when the test ends.
    """
    async with db_engine.connect() as connection:
        transaction = await connection.begin()
        session = AsyncSession(
            bind=connection,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )
        try:
            yield session
        finally:
            await session.close()
            await transaction.rollback()


@pytest_asyncio.fixture
async def investigation(db_session: AsyncSession) -> Investigation:
    """An investigation row, since context versions reference one by foreign key."""
    row = Investigation(
        id=str(uuid.uuid4()),
        idempotency_key=f"test-{uuid.uuid4()}",
        incident_path="nettrace/simulator/data/incidents/bad_config_push-42",
        trigger_alarm_id="alm-820b12557cbb",
        status=InvestigationStatus.QUEUED,
    )
    db_session.add(row)
    await db_session.flush()
    return row
