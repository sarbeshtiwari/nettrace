"""FastAPI application.

Health, the investigation routes and the Prometheus endpoint.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from nettrace.api.routes import health, investigations, metrics
from nettrace.config import get_settings
from nettrace.db.session import dispose_engine
from nettrace.telemetry.logging import configure_logging
from nettrace.telemetry.tracing import configure_tracing


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Configure telemetry on startup and release database connections on shutdown.

    The engine is disposed explicitly: without it, a reload or redeploy leaves pooled
    connections open on the database until they time out.
    """
    settings = get_settings()
    configure_logging(level=settings.log_level, json_output=settings.log_json)
    configure_tracing(
        service_name=settings.otel_service_name,
        endpoint=settings.otel_exporter_otlp_endpoint,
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
    app.include_router(metrics.router)
    app.include_router(investigations.router)
    return app


app = create_app()
