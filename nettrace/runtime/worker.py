"""Worker process.

**This is a milestone 1 placeholder and is labelled as one.** The PostgreSQL job queue it
will poll does not exist yet; it arrives in milestone 3 together with
``SELECT ... FOR UPDATE SKIP LOCKED``, lease acquisition, heartbeats and checkpoint
recovery.

What it does today is verify the parts of the deployment that can be verified now: the
worker container starts, reaches the database, and shuts down cleanly on a signal. That is
genuinely worth having wired up before the queue is built, because a worker that cannot
reach Postgres fails the same way whether or not there is a queue.

It deliberately does no work and claims none. It logs a heartbeat and waits.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
from typing import Final

from sqlalchemy import text

from nettrace.config import get_settings
from nettrace.db.session import dispose_engine, session_scope

logger = logging.getLogger("nettrace.worker")

#: Seconds between heartbeats. Replaced in milestone 3 by the lease heartbeat interval.
HEARTBEAT_SECONDS: Final = 15.0


async def check_database() -> None:
    """Verify the database is reachable, raising if it is not.

    Failing loudly at startup is the point: a worker that silently starts without a usable
    database would look healthy while being unable to claim any job.
    """
    async with session_scope() as session:
        await session.execute(text("SELECT 1"))
    logger.info("database reachable")


async def run(stop: asyncio.Event) -> None:
    """Run until *stop* is set."""
    await check_database()
    logger.warning(
        "worker is a milestone 1 placeholder: no job queue exists yet, so no work is claimed"
    )

    while not stop.is_set():
        logger.info("worker heartbeat; idle (queue arrives in milestone 3)")
        with contextlib.suppress(TimeoutError):
            # Waiting on the event rather than sleeping means a shutdown signal is acted
            # on immediately instead of after the current interval elapses.
            await asyncio.wait_for(stop.wait(), timeout=HEARTBEAT_SECONDS)

    logger.info("worker stopping")


async def main() -> None:
    """Entry point: configure logging, install signal handlers, run."""
    settings = get_settings()
    logging.basicConfig(
        level=settings.log_level,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signal_name in ("SIGINT", "SIGTERM"):
        received = getattr(signal, signal_name, None)
        if received is None:
            continue
        try:
            loop.add_signal_handler(received, stop.set)
        except NotImplementedError:
            # Windows does not support add_signal_handler for SIGTERM. Containers run
            # Linux, so this only affects local development on the host.
            signal.signal(received, lambda *_: stop.set())

    try:
        await run(stop)
    finally:
        await dispose_engine()


if __name__ == "__main__":
    asyncio.run(main())
