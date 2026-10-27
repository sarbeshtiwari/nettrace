"""Health check.

Checks the database rather than returning a static ``ok``. A health endpoint that passes
while the database is unreachable tells an orchestrator to keep sending traffic to a
process that cannot serve it.
"""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Response, status
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from nettrace.db.session import get_session

router = APIRouter(tags=["health"])

#: The Annotated form of Depends keeps the dependency out of the default argument, which
#: both reads better and avoids a mutable-call-in-default lint.
SessionDep = Annotated[AsyncSession, Depends(get_session)]


class HealthResponse(BaseModel):
    """Result of a health check."""

    status: Literal["ok", "degraded"]
    database: Literal["up", "down"]
    detail: str | None = None


@router.get("/healthz", response_model=HealthResponse)
async def healthz(
    response: Response,
    session: SessionDep,
) -> HealthResponse:
    """Report whether the service and its database are usable."""
    try:
        await session.execute(text("SELECT 1"))
    except SQLAlchemyError as exc:
        # Only database errors are caught. Anything else is a genuine bug and should
        # surface as a 500 rather than being reported as a tidy "degraded".
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return HealthResponse(
            status="degraded", database="down", detail=str(exc.__class__.__name__)
        )

    return HealthResponse(status="ok", database="up")
