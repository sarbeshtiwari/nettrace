"""FastAPI application.

Milestone 1 exposes only the health check. Investigation routes, Server-Sent Events and the
Prometheus endpoint arrive in milestones 3 and 4; adding stubs for them now would create
endpoints that answer without doing anything.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from nettrace.api.routes import health
from nettrace.config import get_settings
from nettrace.db.session import dispose_engine


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Configure logging on startup and release database connections on shutdown.

    The engine is disposed explicitly: without it, a reload or redeploy leaves pooled
    connections open on the database until they time out.
    """
    settings = get_settings()
    logging.basicConfig(
        level=settings.log_level,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    logging.getLogger(__name__).info("nettrace api starting")
    try:
        yield
    finally:
        await dispose_engine()


def create_app() -> FastAPI:
    """Build the application.

    A factory rather than a module-level instance so tests can construct an app with
    overridden dependencies without import-time side effects.
    """
    app = FastAPI(
        title="NetTrace",
        version="0.1.0",
        summary="Agentic network-incident investigator over simulated telecom data",
        lifespan=lifespan,
    )
    app.include_router(health.router)
    return app


app = create_app()
