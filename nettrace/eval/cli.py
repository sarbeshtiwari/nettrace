"""Command line for the evaluation harness.

``python -m nettrace.eval run`` generates the dataset if needed, investigates every case, and
writes the report. Nothing is cached between runs: the point of running it is to find out what
the current code does.

Cases run **sequentially**. Running them concurrently would be faster and would make the cost
figures meaningless - twelve investigations contending for the same provider slots and the same
connection pool measures the contention, not the investigation.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import time
from pathlib import Path

from nettrace.eval import ablation
from nettrace.eval.dataset import DEFAULT_EVAL_ROOT, DEFAULT_SEEDS, build_dataset
from nettrace.eval.report import build_metadata, current_commit, render
from nettrace.eval.runner import CaseResult, build_llm_provider, database_is_ready, run_case
from nettrace.simulator.scenarios import scenario_names
from nettrace.telemetry.logging import configure_logging

logger = logging.getLogger("nettrace.eval")

#: Where the report is written. Outside the package because it is a result, not code, and a
#: reader looking for results should not have to know the package layout.
DEFAULT_REPORT = Path("eval/results.md")

#: Where the ablation comparison is written.
DEFAULT_ABLATION_REPORT = Path("eval/ablations.md")


def _parse_seeds(raw: str) -> tuple[int, ...]:
    try:
        return tuple(int(part) for part in raw.split(",") if part.strip())
    except ValueError as exc:
        raise SystemExit(f"seeds must be a comma-separated list of integers: {exc}") from exc


async def _run(arguments: argparse.Namespace) -> int:
    reason = await database_is_ready()
    if reason:
        # Checked once rather than discovered twelve times. An evaluation that reports every
        # case as failed because nothing applied the migrations is a confusing way to say
        # "run make migrate".
        logger.error("the database is not usable: %s", reason)
        logger.error("start it with `make up && make migrate`")
        return 2

    scenarios = (
        tuple(arguments.scenarios.split(",")) if arguments.scenarios else tuple(scenario_names())
    )
    seeds = _parse_seeds(arguments.seeds)

    logger.info("generating the dataset: %s scenarios x %s seeds", len(scenarios), len(seeds))
    dataset = build_dataset(
        scenarios=scenarios,
        seeds=seeds,
        root=Path(arguments.data_root),
        regenerate=arguments.regenerate,
    )

    provider = build_llm_provider(arguments.provider)
    logger.info(
        "running %s cases on provider=%s model=%s", len(dataset), arguments.provider, provider.model
    )

    started = time.perf_counter()
    results: list[CaseResult] = []
    for index, case in enumerate(dataset, start=1):
        logger.info("[%s/%s] %s", index, len(dataset), case.name)
        result = await run_case(case, provider=provider)
        results.append(result)

        if result.error is not None:
            logger.warning("  failed: %s", result.error)
        else:
            logger.info(
                "  concluded %s @ %s (truth %s @ %s) %s",
                result.conclusion.predicted_root_cause,
                result.conclusion.predicted_root_entity or "-",
                case.truth.root_cause_type,
                case.truth.root_entity or "-",
                "correct" if result.conclusion.fully_correct else "INCORRECT",
            )

    duration = time.perf_counter() - started
    destination = Path(arguments.out)
    metadata = build_metadata(
        provider=arguments.provider,
        model=provider.model,
        scenarios=len(scenarios),
        seeds=seeds,
        duration_seconds=duration,
        # The report's own directory is dirty by definition once a report has been written
        # to it, so it does not count as uncommitted code.
        ignoring=destination.parent.as_posix(),
    )

    report = render(metadata, results)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(report, encoding="utf-8")

    correct = sum(1 for item in results if item.conclusion.fully_correct)
    logger.info("%s/%s fully correct in %.1fs", correct, len(results), duration)
    logger.info("report written to %s", destination)

    # A failed case is a non-zero exit so CI can gate on it, but an incorrect conclusion is
    # not: accuracy is a measurement, and a harness that fails the build when a number moves
    # would make people stop running it.
    return 1 if any(item.error is not None for item in results) else 0


async def _ablate(arguments: argparse.Namespace) -> int:
    reason = await database_is_ready()
    if reason:
        logger.error("the database is not usable: %s", reason)
        return 2

    scenarios = (
        tuple(arguments.scenarios.split(",")) if arguments.scenarios else tuple(scenario_names())
    )
    seeds = _parse_seeds(arguments.seeds)
    dataset = build_dataset(
        scenarios=scenarios,
        seeds=seeds,
        root=Path(arguments.data_root),
    )
    provider = build_llm_provider(arguments.provider)

    budgets = tuple(int(part) for part in arguments.budgets.split(",") if part.strip())
    variants = []
    for budget in budgets:
        logger.info("running %s cases at a handoff budget of %s tokens", len(dataset), budget)
        variants.append(
            await ablation.run_variant(
                dataset,
                provider=provider,
                handoff_budget=budget,
                label=f"budget={budget}",
            )
        )
        logger.info("  %s/%s fully correct", variants[-1].fully_correct, len(variants[-1].results))

    report = ablation.render(
        variants,
        provider=arguments.provider,
        model=provider.model,
        commit=current_commit(ignoring=Path(arguments.out).parent.as_posix()),
    )
    destination = Path(arguments.out)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(report, encoding="utf-8")
    logger.info("ablation report written to %s", destination)

    return 1 if any(variant.failed for variant in variants) else 0


def main(argv: list[str] | None = None) -> int:
    """Entry point."""
    parser = argparse.ArgumentParser(
        prog="python -m nettrace.eval",
        description="Investigate the golden dataset and grade the results.",
    )
    subcommands = parser.add_subparsers(dest="command", required=True)

    run = subcommands.add_parser("run", help="run the dataset and write a report")
    run.add_argument(
        "--provider",
        default="fake",
        choices=("fake", "anthropic"),
        help="which LLM provider to investigate with (default: fake)",
    )
    run.add_argument(
        "--seeds",
        default=",".join(str(seed) for seed in DEFAULT_SEEDS),
        help="comma-separated seeds (default: %(default)s)",
    )
    run.add_argument(
        "--scenarios",
        default="",
        help="comma-separated scenario names (default: all registered)",
    )
    run.add_argument("--out", default=str(DEFAULT_REPORT), help="report path")
    run.add_argument("--data-root", default=str(DEFAULT_EVAL_ROOT), help="incident directory")
    run.add_argument(
        "--regenerate",
        action="store_true",
        help="regenerate incidents even if they are already on disk",
    )

    ablate = subcommands.add_parser(
        "ablate", help="run the dataset at several handoff budgets and compare"
    )
    ablate.add_argument("--provider", default="fake", choices=("fake", "anthropic"))
    ablate.add_argument("--seeds", default=",".join(str(seed) for seed in DEFAULT_SEEDS))
    ablate.add_argument("--scenarios", default="")
    ablate.add_argument(
        "--budgets",
        default=",".join(str(budget) for budget in ablation.DEFAULT_BUDGETS),
        help="comma-separated handoff budgets in tokens (default: %(default)s)",
    )
    ablate.add_argument("--out", default=str(DEFAULT_ABLATION_REPORT))
    ablate.add_argument("--data-root", default=str(DEFAULT_EVAL_ROOT))

    arguments = parser.parse_args(argv)
    configure_logging(level="INFO", json_output=False)

    command = _ablate if arguments.command == "ablate" else _run

    if sys.platform == "win32":
        # psycopg's async driver refuses Windows' default ProactorEventLoop, and the context
        # service reaches PostgreSQL through it. Same structure as the worker's entry point,
        # for the same reason.
        with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
            return runner.run(command(arguments))
    else:
        return asyncio.run(command(arguments))


if __name__ == "__main__":
    raise SystemExit(main())
