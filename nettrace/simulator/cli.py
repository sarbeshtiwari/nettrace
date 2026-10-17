"""Command-line entry point for the incident simulator.

Built on argparse rather than a CLI framework: the simulator has two commands and no need
for a dependency to express them.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from nettrace.simulator.generator import DEFAULT_DATA_ROOT, generate_incident
from nettrace.simulator.scenarios import SCENARIOS, UnknownScenarioError, scenario_names


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nettrace-incident",
        description="Generate deterministic simulated network incidents.",
    )
    subcommands = parser.add_subparsers(dest="command", required=True)

    generate = subcommands.add_parser("generate", help="generate one incident")
    generate.add_argument("--scenario", required=True, help="scenario name")
    generate.add_argument("--seed", required=True, type=int, help="deterministic seed")
    generate.add_argument(
        "--root",
        type=Path,
        default=DEFAULT_DATA_ROOT,
        help=f"output directory (default: {DEFAULT_DATA_ROOT})",
    )
    generate.add_argument(
        "--no-noise",
        action="store_true",
        help="omit noise injection; for inspecting a scenario's signal in isolation",
    )

    subcommands.add_parser("list", help="list available scenarios")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the CLI. Returns the process exit code."""
    args = _build_parser().parse_args(argv)

    if args.command == "list":
        for name in scenario_names():
            print(f"{name:<24} {SCENARIOS[name].description}")
        return 0

    try:
        summary = generate_incident(
            args.scenario,
            args.seed,
            root=args.root,
            with_noise=not args.no_noise,
        )
    except UnknownScenarioError as exc:
        print(f"error: {exc.args[0]}", file=sys.stderr)
        return 2

    print(f"incident written to {summary.paths.directory}")
    print(f"  scenario        {summary.scenario} (seed {summary.seed})")
    print(f"  root cause      {summary.root_cause_type}")
    print(f"  root entity     {summary.root_entity}")
    print(f"  trigger alarm   {summary.trigger_alarm_id}")
    print(
        f"  records         {summary.alarm_count} alarms, {summary.log_count} logs, "
        f"{summary.config_change_count} config changes, {summary.kpi_sample_count} KPI samples"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
