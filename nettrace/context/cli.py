"""Command-line inspection of investigation contexts.

Built so that debugging never requires asking a model what happened. Every question worth
asking of a context - what does it hold now, what did it hold when that agent ran, what did
that patch actually change - is answerable from a terminal against the real database.

The ``demo`` command builds a complete worked investigation so the whole fabric can be
exercised end to end before any agents exist.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import uuid
from datetime import UTC, datetime, timedelta

from nettrace.context.handoff import HandoffRequest, build_handoff
from nettrace.context.patches import ContextPatch, HypothesisRescore, QuestionAnswer
from nettrace.context.replay import diff_context_versions
from nettrace.context.schemas import (
    Evidence,
    EvidenceSource,
    Hypothesis,
    InvestigationContext,
    InvestigationStatus,
    Question,
    evidence_id,
)
from nettrace.context.versions import ContextService, new_context
from nettrace.db.models import Investigation
from nettrace.db.session import dispose_engine, session_scope


def _print_context(context: InvestigationContext) -> None:
    print(f"investigation  {context.investigation_id}")
    print(f"version        {context.version}")
    print(f"status         {context.status.value}")
    print(f"round          {context.round_number}")
    print(f"trigger alarm  {context.trigger_alarm_id}")
    print(f"scope          {', '.join(context.scope_entities) or '(none)'}")
    print(f"token budget   {context.remaining_token_budget} remaining")

    print(f"\nevidence ({len(context.evidence)} active, {len(context.archived_evidence)} archived)")
    for item in sorted(context.evidence.values(), key=lambda e: (e.observed_at, e.id)):
        marker = "S" if item.is_summary else " "
        print(
            f"  {marker} {item.id}  {item.observed_at.isoformat()}  "
            f"{item.source.value:<14} {item.entity:<16} conf={item.confidence:<5} "
            f"{item.summary[:60]}"
        )

    if context.hypotheses:
        print(f"\nhypotheses ({len(context.hypotheses)}), strongest first")
        for hypothesis in context.ranked_hypotheses():
            print(f"  {hypothesis.id}  score={hypothesis.score:<5} {hypothesis.statement[:70]}")
            print(
                f"      root cause: {hypothesis.root_cause_type} at {hypothesis.root_entity}; "
                f"{len(hypothesis.supporting_evidence)} supporting, "
                f"{len(hypothesis.contradicting_evidence)} contradicting"
            )
            if hypothesis.score_factors:
                factors = ", ".join(
                    f"{name}={value}" for name, value in sorted(hypothesis.score_factors.items())
                )
                print(f"      factors: {factors}")

    if context.open_questions:
        print(f"\nopen questions ({len(context.open_questions)})")
        for question in context.open_questions.values():
            print(f"  {question.id}  [{question.asked_by}] {question.text}")

    if context.closed_questions:
        print(f"\nanswered questions ({len(context.closed_questions)})")
        for question in context.closed_questions.values():
            print(f"  {question.id}  {question.text}")
            print(f"      -> {question.answer} ({question.answered_by})")

    dangling = context.dangling_evidence_references()
    if dangling:
        print(f"\nWARNING: {len(dangling)} hypothesis citation(s) reference missing evidence")


async def _show(investigation_id: str, version: int | None) -> int:
    async with session_scope() as session:
        service = ContextService(session)
        context = await service.get_context_at_version(investigation_id, version)
        _print_context(context)
    return 0


async def _history(investigation_id: str) -> int:
    async with session_scope() as session:
        service = ContextService(session)
        for record in await service.list_versions(investigation_id):
            parent = "-" if record.parent_version is None else str(record.parent_version)
            print(
                f"v{record.version:<4} parent={parent:<4} {record.author_agent:<20} "
                f"{record.created_at.isoformat()}  {record.summary}"
            )
    return 0


async def _show_patch(investigation_id: str, version: int) -> int:
    async with session_scope() as session:
        service = ContextService(session)
        patch = await service.get_patch(investigation_id, version)
        print(patch.model_dump_json(indent=2))
    return 0


async def _diff(investigation_id: str, from_version: int, to_version: int) -> int:
    async with session_scope() as session:
        service = ContextService(session)
        diff = await diff_context_versions(service, investigation_id, from_version, to_version)

        print(f"v{diff.from_version} -> v{diff.to_version}: {diff.summary()}")
        print(f"authors: {', '.join(diff.authors) or '(none)'}\n")
        for item in diff.evidence_added:
            print(f"  + evidence {item.id}  {item.entity:<16} {item.summary[:60]}")
        for change in diff.evidence_updated:
            print(
                f"  ~ evidence {change.after.id}  confidence "
                f"{change.before.confidence} -> {change.after.confidence}"
            )
        for item in diff.evidence_removed:
            print(f"  - evidence {item.id}")
        for hypothesis in diff.hypotheses_added:
            print(f"  + hypothesis {hypothesis.id}  score={hypothesis.score}")
        for update in diff.hypotheses_updated:
            print(
                f"  ~ hypothesis {update.after.id}  score "
                f"{update.before.score} -> {update.after.score} ({update.score_delta:+})"
            )
        for question in diff.questions_opened:
            print(f"  + question {question.id}  {question.text}")
        for question in diff.questions_closed:
            print(f"  - question {question.id}  answered: {question.answer}")
    return 0


async def _handoff(investigation_id: str, agent: str, entity: str, budget: int) -> int:
    async with session_scope() as session:
        service = ContextService(session)
        context = await service.get_head(investigation_id)
        view = build_handoff(
            context,
            HandoffRequest(
                agent=agent,
                task=f"investigate {entity}",
                focus_entities=frozenset({entity}),
                token_budget=budget,
            ),
        )

    print(f"handoff to {view.agent} at context v{view.context_version}")
    print(f"budget {view.token_budget}, estimated {view.estimated_tokens} tokens")
    print(f"carrying {len(view.evidence)} evidence, omitting {len(view.excluded)}\n")
    for item in view.evidence:
        factors = ", ".join(f"{name}={value}" for name, value in sorted(item.factors.items()))
        print(f"  score={item.score:<7} {item.evidence.entity:<16} {item.evidence.summary[:50]}")
        print(f"      {factors}")
    if view.excluded:
        print("\nomitted:")
        for omitted in view.excluded[:10]:
            print(f"  score={omitted.score:<7} {omitted.entity:<16} {omitted.reason}")
    print(f"\nnote for the prompt:\n  {view.exclusion_note()}")
    return 0


def _demo_evidence(moment: datetime) -> tuple[Evidence, Evidence, Evidence]:
    """Three pieces of evidence modelled on the bad-configuration-push scenario."""
    config = Evidence(
        id=evidence_id(EvidenceSource.CONFIG_CHANGE, "cfg-e909d97d2a70", moment),
        source=EvidenceSource.CONFIG_CHANGE,
        entity="site:BLR-004",
        observed_at=moment,
        summary="carrier_config change: carrier_2_admin_state 'unlocked' -> 'locked' by d.rao",
        payload_ref="config_changes.jsonl#cfg-e909d97d2a70",
        confidence=0.95,
        produced_by="config_analyst",
    )
    alarm = Evidence(
        id=evidence_id(EvidenceSource.ALARM, "alm-820b12557cbb", moment + timedelta(minutes=3)),
        source=EvidenceSource.ALARM,
        entity="cell:BLR-0042",
        observed_at=moment + timedelta(minutes=3, seconds=12),
        summary="critical alarm cell_out_of_service (standing): cell is administratively locked",
        payload_ref="alarms.jsonl#alm-820b12557cbb",
        confidence=0.9,
        produced_by="alarm_analyst",
    )
    kpi = Evidence(
        id=evidence_id(
            EvidenceSource.KPI,
            "cell:BLR-0042:availability_pct:before_after",
            moment - timedelta(hours=3),
            moment + timedelta(hours=1),
        ),
        source=EvidenceSource.KPI,
        entity="cell:BLR-0042",
        observed_at=moment - timedelta(hours=3),
        observed_until=moment + timedelta(hours=1),
        summary="availability_pct mean 99.75 -> 0.0 (-100.0%) across the incident start",
        payload_ref="kpis.parquet#cell:BLR-0042/availability_pct",
        confidence=0.85,
        produced_by="kpi_analyst",
    )
    return config, alarm, kpi


async def _demo() -> int:
    """Build a worked investigation and walk its history.

    Exercises genesis, four patches from four agents, a rejected stale patch, replay at
    every version, a diff and a handoff view - the whole fabric, against the real database.
    """
    moment = datetime(2026, 12, 1, 4, 54, tzinfo=UTC)
    investigation_id = str(uuid.uuid4())
    config, alarm, kpi = _demo_evidence(moment)

    async with session_scope() as session:
        session.add(
            Investigation(
                id=investigation_id,
                idempotency_key=f"demo-{investigation_id}",
                incident_path="nettrace/simulator/data/incidents/bad_config_push-42",
                trigger_alarm_id="alm-820b12557cbb",
            )
        )
        await session.flush()

        service = ContextService(session)
        await service.create_context(
            new_context(
                investigation_id=investigation_id,
                trigger_alarm_id="alm-820b12557cbb",
                scope_entities=("cell:BLR-0042",),
                token_budget=20_000,
            )
        )
        print(f"created investigation {investigation_id} at version 0\n")

        question = Question(
            id="q-rollback",
            text="has the carrier lock been rolled back?",
            asked_by="triage",
            entities=("site:BLR-004",),
        )
        await service.apply_patch(
            ContextPatch(
                investigation_id=investigation_id,
                parent_version=0,
                author="triage",
                add_evidence=(alarm,),
                add_scope_entities=("site:BLR-004",),
                open_questions=(question,),
                set_status=InvestigationStatus.INVESTIGATING,
                advance_round=True,
                tokens_spent=1200,
            )
        )
        await service.apply_patch(
            ContextPatch(
                investigation_id=investigation_id,
                parent_version=1,
                author="config_analyst",
                add_evidence=(config,),
                add_hypotheses=(
                    Hypothesis(
                        id="hyp-config",
                        statement=(
                            "a carrier lock pushed to site:BLR-004 took cell:BLR-0042 "
                            "out of service"
                        ),
                        supporting_evidence=(config.id, alarm.id),
                        score=0.4,
                        proposed_by="config_analyst",
                        root_cause_type="bad_config_push",
                        root_entity="site:BLR-004",
                    ),
                ),
                tokens_spent=2400,
            )
        )
        await service.apply_patch(
            ContextPatch(
                investigation_id=investigation_id,
                parent_version=2,
                author="kpi_analyst",
                add_evidence=(kpi,),
                tokens_spent=3100,
            )
        )

        # A stale patch, to show the rejection is real rather than theoretical.
        stale = ContextPatch(
            investigation_id=investigation_id,
            parent_version=1,
            author="log_analyst",
            tokens_spent=400,
        )
        try:
            await service.apply_patch(stale)
        except Exception as exc:  # noqa: BLE001 - the demo reports whatever came back
            print(f"stale patch rejected as expected: {exc}\n")

        await service.apply_patch(
            ContextPatch(
                investigation_id=investigation_id,
                parent_version=3,
                author="hypothesis_ranker",
                rescore_hypotheses=(
                    HypothesisRescore(
                        hypothesis_id="hyp-config",
                        score=0.88,
                        add_supporting=(kpi.id,),
                        score_factors={
                            "temporal_correlation": 0.95,
                            "topology_fit": 0.9,
                            "source_reliability": 0.95,
                        },
                    ),
                ),
                close_questions=(
                    QuestionAnswer(
                        question_id="q-rollback",
                        answer="no, the lock is still in place",
                        answered_by="config_analyst",
                    ),
                ),
                set_status=InvestigationStatus.RANKING,
                tokens_spent=1800,
            )
        )

    print("version history:")
    await _history(investigation_id)

    print("\nhead context:")
    await _show(investigation_id, None)

    print("\ndiff v0 -> v4:")
    await _diff(investigation_id, 0, 4)

    print("\nhandoff view for the KPI analyst:")
    await _handoff(investigation_id, "kpi_analyst", "cell:BLR-0042", 4000)

    print(f"\ninspect further with:\n  make context-show ID={investigation_id}")
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nettrace-context",
        description="Inspect investigation contexts, patches and handoff views.",
    )
    subcommands = parser.add_subparsers(dest="command", required=True)

    subcommands.add_parser("demo", help="build a worked investigation and walk its history")

    show = subcommands.add_parser("show", help="print a context")
    show.add_argument("--investigation", required=True)
    show.add_argument("--version", type=int, default=None, help="default: the head")

    history = subcommands.add_parser("history", help="list the version history")
    history.add_argument("--investigation", required=True)

    patch = subcommands.add_parser("patch", help="print the patch that produced a version")
    patch.add_argument("--investigation", required=True)
    patch.add_argument("--version", type=int, required=True)

    diff = subcommands.add_parser("diff", help="diff two versions")
    diff.add_argument("--investigation", required=True)
    diff.add_argument("--from", dest="from_version", type=int, required=True)
    diff.add_argument("--to", dest="to_version", type=int, required=True)

    handoff = subcommands.add_parser("handoff", help="preview an agent's handoff view")
    handoff.add_argument("--investigation", required=True)
    handoff.add_argument("--agent", default="kpi_analyst")
    handoff.add_argument("--entity", required=True)
    handoff.add_argument("--budget", type=int, default=4000)

    return parser


async def _dispatch(args: argparse.Namespace) -> int:
    try:
        match args.command:
            case "demo":
                return await _demo()
            case "show":
                return await _show(args.investigation, args.version)
            case "history":
                return await _history(args.investigation)
            case "patch":
                return await _show_patch(args.investigation, args.version)
            case "diff":
                return await _diff(args.investigation, args.from_version, args.to_version)
            case "handoff":
                return await _handoff(args.investigation, args.agent, args.entity, args.budget)
            case _:
                print(f"unknown command {args.command}", file=sys.stderr)
                return 2
    finally:
        await dispose_engine()


def main(argv: list[str] | None = None) -> int:
    """Run the CLI. Returns the process exit code."""
    args = _build_parser().parse_args(argv)
    try:
        return asyncio.run(_dispatch(args))
    except (LookupError, ValueError) as exc:
        # Expected, explainable failures: unknown investigation, version out of range, a
        # rejected patch. Anything else is a bug and should surface with its traceback.
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
