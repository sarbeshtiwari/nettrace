"""Investigation endpoints.

Creation is idempotent, enforced by a unique constraint rather than by a check-then-insert.
Two concurrent requests carrying the same ``Idempotency-Key`` both find no existing row,
both insert, and exactly one succeeds - the loser catches the integrity error and returns the
winner's investigation. Checking first and inserting second would let both through.

Creation returns 202, not 201. The investigation is queued, not performed: nothing has been
investigated by the time the response is written, and a 201 would imply otherwise.

Events are Server-Sent Events over the persisted step history rather than an in-memory
subscription. A client that reconnects resumes from the last sequence it saw, and a client
that connects late still sees everything from the beginning - neither of which an in-process
pub/sub could offer, and both of which matter when the work outlives any one HTTP request.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Annotated, Any, Final

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sse_starlette.sse import EventSourceResponse

from nettrace.context.replay import diff_context_versions
from nettrace.context.schemas import InvestigationContext
from nettrace.context.versions import (
    ContextNotFoundError,
    ContextService,
    VersionNotFoundError,
    new_context,
)
from nettrace.db.models import AgentStep, Investigation, InvestigationStatus, JobStatus
from nettrace.db.session import get_session, session_scope
from nettrace.runtime import queue
from nettrace.telemetry import metrics

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/investigations", tags=["investigations"])

SessionDep = Annotated[AsyncSession, Depends(get_session)]

#: Token budget granted to a new investigation.
DEFAULT_TOKEN_BUDGET: Final = 200_000

#: How often the event stream looks for new steps.
EVENT_POLL_SECONDS: Final = 1.0

#: How long a stream waits with nothing happening before closing. Bounded so an abandoned
#: connection cannot hold a database session open indefinitely.
EVENT_IDLE_TIMEOUT_SECONDS: Final = 300.0


class CreateInvestigationRequest(BaseModel):
    """Body of a creation request."""

    #: Directory holding the incident's evidence.
    incident_path: str = Field(min_length=1)
    #: The alarm this investigation starts from.
    trigger_alarm_id: str = Field(min_length=1)
    token_budget: int = Field(default=DEFAULT_TOKEN_BUDGET, ge=1000)


class InvestigationSummary(BaseModel):
    """What a client sees about an investigation."""

    id: str
    status: str
    incident_path: str
    trigger_alarm_id: str
    context_version: int
    created_at: datetime
    job_status: str | None = None
    job_attempts: int = 0


class ContextResponse(BaseModel):
    """A context at some version."""

    investigation_id: str
    version: int
    status: str
    round_number: int
    scope_entities: list[str]
    evidence_count: int
    archived_evidence_count: int
    hypotheses: list[dict[str, Any]]
    open_questions: list[dict[str, Any]]
    remaining_token_budget: int


class ApprovalRequest(BaseModel):
    """A human decision on proposed remediation."""

    approved: bool
    note: str | None = Field(default=None, max_length=500)


def _summarize(
    investigation: Investigation,
    context_version: int,
    job: Any,
    *,
    context_status: str | None = None,
) -> InvestigationSummary:
    """Render an investigation for a client.

    The status comes from the context when one has been read, because that is where it
    actually changes - agents advance the context's status through patches, and the column on
    the investigations row only records what it was at creation.
    """
    return InvestigationSummary(
        id=investigation.id,
        status=context_status or investigation.status.value,
        incident_path=investigation.incident_path,
        trigger_alarm_id=investigation.trigger_alarm_id,
        context_version=context_version,
        created_at=investigation.created_at,
        job_status=job.status.value if job is not None else None,
        job_attempts=job.attempts if job is not None else 0,
    )


def _render_context(context: InvestigationContext) -> ContextResponse:
    return ContextResponse(
        investigation_id=context.investigation_id,
        version=context.version,
        status=context.status.value,
        round_number=context.round_number,
        scope_entities=list(context.scope_entities),
        evidence_count=len(context.evidence),
        archived_evidence_count=len(context.archived_evidence),
        hypotheses=[
            {
                "id": hypothesis.id,
                "statement": hypothesis.statement,
                "root_cause_type": hypothesis.root_cause_type,
                "root_entity": hypothesis.root_entity,
                "claimed_confidence": hypothesis.score,
                "supporting_evidence": list(hypothesis.supporting_evidence),
                "contradicting_evidence": list(hypothesis.contradicting_evidence),
                "score_factors": hypothesis.score_factors,
            }
            for hypothesis in context.ranked_hypotheses()
        ],
        open_questions=[
            {"id": question.id, "text": question.text, "asked_by": question.asked_by}
            for question in context.open_questions.values()
        ],
        remaining_token_budget=context.remaining_token_budget,
    )


@router.post("", status_code=status.HTTP_202_ACCEPTED, response_model=InvestigationSummary)
async def create_investigation(
    request: CreateInvestigationRequest,
    response: Response,
    session: SessionDep,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> InvestigationSummary:
    """Queue an investigation.

    Requires an ``Idempotency-Key``. Retrying with the same key returns the original
    investigation rather than creating a second one - which matters because the caller is
    usually an alarm pipeline that will retry on any ambiguous response.
    """
    if not idempotency_key:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="the Idempotency-Key header is required",
        )

    existing = await session.execute(
        select(Investigation).where(Investigation.idempotency_key == idempotency_key)
    )
    found = existing.scalar_one_or_none()
    if found is not None:
        response.status_code = status.HTTP_200_OK
        head = await ContextService(session).head_version(found.id)
        job = await _safe_job(session, found.id)
        return _summarize(found, head, job)

    investigation = Investigation(
        id=str(uuid.uuid4()),
        idempotency_key=idempotency_key,
        incident_path=request.incident_path,
        trigger_alarm_id=request.trigger_alarm_id,
        status=InvestigationStatus.QUEUED,
    )
    session.add(investigation)

    try:
        await session.flush()
    except IntegrityError:
        # Another request with the same key won the race. The constraint is the guarantee;
        # the lookup above is only an optimisation that avoids reaching this path usually.
        await session.rollback()
        again = await session.execute(
            select(Investigation).where(Investigation.idempotency_key == idempotency_key)
        )
        winner = again.scalar_one()
        response.status_code = status.HTTP_200_OK
        head = await ContextService(session).head_version(winner.id)
        return _summarize(winner, head, await _safe_job(session, winner.id))

    service = ContextService(session)
    await service.create_context(
        new_context(
            investigation_id=investigation.id,
            trigger_alarm_id=request.trigger_alarm_id,
            token_budget=request.token_budget,
        )
    )

    try:
        job = await queue.enqueue(session, investigation.id)
    except queue.QueueFullError as exc:
        await session.rollback()
        # Counted here rather than inferred from HTTP status codes, because a 429 from a
        # proxy's own rate limiter and a 429 from a full queue need different responses -
        # one means slow down, the other means add workers.
        metrics.requests_rejected_total.labels(reason="queue_full").inc()
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=str(exc),
            headers={"Retry-After": str(exc.retry_after_seconds)},
        ) from exc

    return _summarize(investigation, 0, job)


async def _safe_job(session: AsyncSession, investigation_id: str) -> Any:
    try:
        return await queue.get_job(session, investigation_id)
    except queue.JobNotFoundError:
        return None


async def _require(session: AsyncSession, investigation_id: str) -> Investigation:
    investigation = await session.get(Investigation, investigation_id)
    if investigation is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"no investigation {investigation_id}",
        )
    return investigation


@router.get("/{investigation_id}", response_model=InvestigationSummary)
async def get_investigation(investigation_id: str, session: SessionDep) -> InvestigationSummary:
    """Current state of one investigation."""
    investigation = await _require(session, investigation_id)
    try:
        context = await ContextService(session).get_head(investigation_id)
        head, context_status = context.version, context.status.value
    except ContextNotFoundError:
        head, context_status = 0, None
    return _summarize(
        investigation,
        head,
        await _safe_job(session, investigation_id),
        context_status=context_status,
    )


@router.get("/{investigation_id}/context", response_model=ContextResponse)
async def get_context(
    investigation_id: str,
    session: SessionDep,
    version: int | None = None,
) -> ContextResponse:
    """The investigation context, at the head or at any past version."""
    await _require(session, investigation_id)
    try:
        context = await ContextService(session).get_context_at_version(investigation_id, version)
    except ContextNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except VersionNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return _render_context(context)


@router.get("/{investigation_id}/context/diff")
async def get_context_diff(
    investigation_id: str,
    session: SessionDep,
    from_version: Annotated[int, Query(alias="from")] = 0,
    to_version: Annotated[int | None, Query(alias="to")] = None,
) -> dict[str, Any]:
    """What changed between two versions of the context."""
    await _require(session, investigation_id)
    service = ContextService(session)
    try:
        target = (
            to_version if to_version is not None else await service.head_version(investigation_id)
        )
        diff = await diff_context_versions(service, investigation_id, from_version, target)
    except (ContextNotFoundError, VersionNotFoundError) as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    return {
        "investigation_id": diff.investigation_id,
        "from_version": diff.from_version,
        "to_version": diff.to_version,
        "summary": diff.summary(),
        "authors": list(diff.authors),
        "evidence_added": [item.id for item in diff.evidence_added],
        "evidence_updated": [change.after.id for change in diff.evidence_updated],
        "hypotheses_added": [item.id for item in diff.hypotheses_added],
        "hypotheses_updated": [
            {
                "id": change.after.id,
                "score_delta": change.score_delta,
            }
            for change in diff.hypotheses_updated
        ],
        "questions_opened": [item.id for item in diff.questions_opened],
        "questions_closed": [item.id for item in diff.questions_closed],
        "tokens_spent": diff.tokens_spent,
    }


@router.post("/{investigation_id}/approve", status_code=status.HTTP_202_ACCEPTED)
async def approve(
    investigation_id: str,
    decision: ApprovalRequest,
    session: SessionDep,
) -> dict[str, Any]:
    """Record a human decision on the proposed remediation and resume the investigation.

    The graph is paused on an interrupt until this arrives. Nothing is executed on the
    network either way - approval resumes the graph, which records the decision and ends.
    """
    await _require(session, investigation_id)
    job = await _safe_job(session, investigation_id)
    if job is None or job.status is not JobStatus.AWAITING_APPROVAL:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "this investigation is not awaiting approval "
                f"(job status: {job.status.value if job else 'none'})"
            ),
        )

    await queue.record_approval(
        session, investigation_id, approved=decision.approved, note=decision.note
    )
    await queue.requeue(session, investigation_id)
    return {"investigation_id": investigation_id, "approved": decision.approved, "resumed": True}


@router.post("/{investigation_id}/resume", status_code=status.HTTP_202_ACCEPTED)
async def resume(investigation_id: str, session: SessionDep) -> dict[str, Any]:
    """Put a stopped investigation back in the queue.

    For an investigation that failed, or whose worker died while the lease was already
    released. A worker picks it up and continues from the last checkpoint.
    """
    await _require(session, investigation_id)
    job = await _safe_job(session, investigation_id)
    if job is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="this investigation has no job to resume",
        )
    if job.status is JobStatus.RUNNING:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="this investigation is already running",
        )

    await queue.requeue(session, investigation_id)
    return {"investigation_id": investigation_id, "resumed": True}


@router.post("/{investigation_id}/cancel", status_code=status.HTTP_202_ACCEPTED)
async def cancel(investigation_id: str, session: SessionDep) -> dict[str, Any]:
    """Cancel an investigation.

    Cooperative: a running worker notices on its next heartbeat and stops. Killing it
    mid-patch would only roll the transaction back anyway, and would tell the operator less.
    """
    await _require(session, investigation_id)
    try:
        cancelled = await queue.request_cancellation(session, investigation_id)
    except queue.JobNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    return {
        "investigation_id": investigation_id,
        "cancelled": cancelled,
        "detail": None if cancelled else "the investigation had already finished",
    }


async def _steps_after(investigation_id: str, after: int) -> list[AgentStep]:
    async with session_scope() as session:
        result = await session.execute(
            select(AgentStep)
            .where(AgentStep.investigation_id == investigation_id, AgentStep.sequence > after)
            .order_by(AgentStep.sequence)
        )
        return list(result.scalars().all())


@router.get("/{investigation_id}/events")
async def stream_events(investigation_id: str, session: SessionDep, after: int = -1) -> Any:
    """Stream agent steps as Server-Sent Events.

    Reads the persisted step history rather than an in-memory subscription, so a client that
    reconnects resumes from ``after`` and one that connects late still sees the whole run.
    An in-process subscription could do neither, and the work outlives any one request.
    """
    await _require(session, investigation_id)

    async def events() -> AsyncIterator[dict[str, str]]:
        seen = after
        idle = 0.0
        while idle < EVENT_IDLE_TIMEOUT_SECONDS:
            steps = await _steps_after(investigation_id, seen)
            for step in steps:
                seen = step.sequence
                idle = 0.0
                yield {
                    "event": "agent_step",
                    "id": str(step.sequence),
                    "data": json.dumps(
                        {
                            "sequence": step.sequence,
                            "agent": step.agent,
                            "status": step.status,
                            "context_version_in": step.context_version_in,
                            "context_version_out": step.context_version_out,
                            "tokens": step.total_tokens,
                            "duration_ms": step.duration_ms,
                            "detail": step.detail,
                        }
                    ),
                }

            async with session_scope() as check:
                job = await _safe_job(check, investigation_id)
            if job is not None and (job.is_terminal or job.status is JobStatus.AWAITING_APPROVAL):
                yield {
                    "event": "investigation_finished",
                    "data": json.dumps({"job_status": job.status.value}),
                }
                return

            await asyncio.sleep(EVENT_POLL_SECONDS)
            idle += EVENT_POLL_SECONDS

        yield {"event": "stream_timeout", "data": json.dumps({"reason": "idle"})}

    return EventSourceResponse(events())
