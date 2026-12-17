"""The evaluation harness, end to end against PostgreSQL.

What these verify that the unit tests cannot: that a case actually runs through the real
graph, that the grades come out of a real finished context, and that the harness leaves the
database exactly as it found it. The last one matters more than it looks - a harness that
leaks rows slowly changes the conditions of its own later runs, and the drift would be
attributed to whatever code changed in between.

**These tests want the queue to themselves.** Stop a local worker container with
``make worker-stop``; CI runs none.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from nettrace.db.models import AgentStep, Investigation
from nettrace.eval.dataset import build_case, build_dataset
from nettrace.eval.report import RunMetadata, current_commit, render
from nettrace.eval.runner import build_llm_provider, database_is_ready, run_case
from nettrace.simulator.scenarios import scenario_names

pytestmark = pytest.mark.requires_db


async def _investigation_count(engine: AsyncEngine) -> int:
    async with AsyncSession(engine) as session:
        result = await session.execute(select(func.count()).select_from(Investigation))
        return int(result.scalar_one())


async def test_a_solvable_case_is_graded_correct(db_engine: AsyncEngine, tmp_path: Path) -> None:
    """The baseline. A case the fake provider solves must grade as solved.

    If this fails, either the investigation regressed or the grading did - and the next two
    tests exist to tell those apart.
    """
    case = build_case("link_flapping", 42, root=tmp_path)
    result = await run_case(case, provider=build_llm_provider("fake"))

    assert result.error is None
    assert result.conclusion.fully_correct
    assert result.conclusion.predicted_root_cause == "link_flapping"
    assert result.conclusion.predicted_root_entity == case.truth.root_entity
    assert result.conclusion.system_confidence > 0.5


async def test_the_cause_side_of_the_context_is_fully_covered(
    db_engine: AsyncEngine, tmp_path: Path
) -> None:
    """A correct conclusion is only trustworthy if the evidence for it was actually there.

    Cause-side coverage is the check that separates "reasoned to the answer" from "guessed it":
    the root entity and the chain above it must all have evidence in the finished context.
    """
    case = build_case("bad_config_push", 42, root=tmp_path)
    result = await run_case(case, provider=build_llm_provider("fake"))

    assert result.context.cause_side_coverage == 1.0
    assert result.context.root_entity_covered
    assert result.context.dangling_citations == 0


async def test_a_noise_only_case_grades_as_a_correct_abstention(
    db_engine: AsyncEngine, tmp_path: Path
) -> None:
    """Declining to invent a cause is the right answer, and has to grade as one.

    A harness that scored this as a miss would push every future change towards a system that
    always names something - which is the exact failure the scoring thresholds exist to avoid.
    """
    case = build_case("noise_only", 42, root=tmp_path)
    result = await run_case(case, provider=build_llm_provider("fake"))

    assert result.conclusion.correct_abstention
    assert result.conclusion.fully_correct
    assert not result.conclusion.wrong_cause_asserted
    assert not result.conclusion.missed_real_fault


async def test_cost_is_measured_from_recorded_steps(db_engine: AsyncEngine, tmp_path: Path) -> None:
    """Measured, not estimated. The report quotes these as real figures."""
    case = build_case("capacity_overload", 42, root=tmp_path)
    result = await run_case(case, provider=build_llm_provider("fake"))

    assert result.cost.step_count >= 6, "triage, four analysts and a ranker at minimum"
    assert result.cost.total_tokens > 0
    assert result.cost.total_tokens == result.cost.input_tokens + result.cost.output_tokens
    assert result.cost.context_versions > 1
    assert result.cost.wall_clock_seconds > 0


async def test_the_harness_leaves_no_rows_behind(db_engine: AsyncEngine, tmp_path: Path) -> None:
    """A harness that leaks rows changes the conditions of its own later runs."""
    before = await _investigation_count(db_engine)

    case = build_case("site_power_failure", 42, root=tmp_path)
    await run_case(case, provider=build_llm_provider("fake"))

    assert await _investigation_count(db_engine) == before

    async with AsyncSession(db_engine) as session:
        orphans = await session.execute(
            select(func.count())
            .select_from(AgentStep)
            .where(~AgentStep.investigation_id.in_(select(Investigation.id)))
        )
        assert int(orphans.scalar_one()) == 0


async def test_the_database_check_passes_when_the_database_is_up(
    db_engine: AsyncEngine,
) -> None:
    """Checked once before a run, so a missing migration says so instead of failing
    eighteen cases with an UndefinedTable."""
    assert await database_is_ready() == ""


async def test_a_two_case_run_renders_a_report(db_engine: AsyncEngine, tmp_path: Path) -> None:
    """The whole path: dataset, investigation, grading, Markdown.

    Two cases rather than eighteen - this asserts the report is assembled from real results,
    and the full dataset is run from the command line rather than from the test suite.
    """
    dataset = build_dataset(
        scenarios=("expired_certificate", "noise_only"), seeds=(42,), root=tmp_path
    )
    provider = build_llm_provider("fake")
    results = [await run_case(case, provider=provider) for case in dataset]

    report = render(
        RunMetadata(
            provider="fake",
            model=provider.model,
            scenarios=2,
            seeds=(42,),
            commit=current_commit(),
            finished_at=results[0].case.truth.incident_start,
            duration_seconds=1.0,
        ),
        results,
    )

    assert "# Evaluation results" in report
    assert "expired_certificate-42" in report
    assert "noise_only-42" in report
    assert "**These are fake-provider numbers.**" in report
    assert all(item.error is None for item in results)


def test_the_dataset_covers_every_registered_scenario(tmp_path: Path) -> None:
    """A scenario added to the simulator and not to the dataset would be untested by the
    evaluation while appearing to be covered by it."""
    dataset = build_dataset(seeds=(42,), root=tmp_path)
    assert {case.scenario for case in dataset} == set(scenario_names())
