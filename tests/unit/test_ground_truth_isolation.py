"""Ground truth must not reach an agent.

This is the project's load-bearing evaluation guarantee: if any code an agent can reach were
to open ``truth.json``, every accuracy figure in ``eval/results.md`` would be meaningless, and
nothing about the system's behaviour would look wrong. A leak would be invisible precisely
because the answers would be *better*.

So it is enforced by a test rather than by discipline. The check is a source scan, which is
cruder than a runtime capability boundary and catches the mistake that actually happens:
somebody adds a convenience import of ``read_truth`` to an agent or a tool.

The scan tokenizes rather than matching lines. The first version skipped any line *starting*
with a quote, which missed the continuation lines of a docstring - and immediately produced a
false positive on a docstring that explains why conclusions are directly comparable with
``truth.json``. A guard that cries wolf gets deleted, so it has to be exact.

Two places are allowed to read it, and both are harness rather than agent:

* ``nettrace/eval`` - the grader, which is the whole point of the file existing.
* ``nettrace/runtime/worker.py`` - for the incident start time, which the deterministic
  scorer needs to measure temporal correlation. A real operator knows when the alarm fired
  too; what they do not get is the answer.
"""

from __future__ import annotations

import io
import tokenize
from pathlib import Path
from typing import Final

#: Package directories an agent's execution can reach.
_AGENT_REACHABLE: Final = (
    Path("nettrace/graph"),
    Path("nettrace/tools"),
    Path("nettrace/context"),
    Path("nettrace/llm"),
    Path("nettrace/api"),
)

#: Modules that may read ground truth, with the reason each is allowed to.
_PERMITTED: Final = {
    Path("nettrace/runtime/worker.py"): "needs the incident start for temporal scoring",
    Path("nettrace/simulator/writers.py"): "writes and reads it as the simulator's own output",
    Path("nettrace/simulator/generator.py"): "produces it",
    Path("nettrace/simulator/scenarios/base.py"): "defines its shape",
    Path("nettrace/simulator/cli.py"): "reports what was generated",
}

#: What a read of ground truth looks like in source.
_MARKERS: Final = ("truth.json", "read_truth", "GroundTruth", "ground_truth")


def _code_tokens(path: Path) -> list[tokenize.TokenInfo]:
    """Tokens that are actually code.

    Comments and strings are dropped, because this project's prose discusses ground truth
    constantly - the design is largely *about* withholding it - and matching documentation
    would make the guard useless.
    """
    source = path.read_text(encoding="utf-8")
    readline = io.StringIO(source).readline
    return [
        token
        for token in tokenize.generate_tokens(readline)
        if token.type not in (tokenize.COMMENT, tokenize.STRING, tokenize.NL, tokenize.NEWLINE)
    ]


def _offending_lines(path: Path) -> list[str]:
    found = []
    for token in _code_tokens(path):
        if any(marker in token.string for marker in _MARKERS):
            found.append(f"{path}:{token.start[0]}: {token.line.strip()}")
    return found


def test_no_agent_reachable_module_reads_ground_truth() -> None:
    """The guarantee the whole evaluation rests on."""
    offences: list[str] = []
    for directory in _AGENT_REACHABLE:
        for path in sorted(directory.rglob("*.py")):
            offences.extend(_offending_lines(path))

    assert not offences, (
        "ground truth is reachable from agent code, which would invalidate every "
        "evaluation figure:\n" + "\n".join(offences)
    )


def test_the_permitted_readers_still_exist() -> None:
    """A guard listing files that have been deleted or renamed is a guard that has stopped
    guarding - the exemption list silently becomes fiction."""
    missing = [str(path) for path in _PERMITTED if not path.exists()]
    assert not missing, f"the exemption list names files that no longer exist: {missing}"


def test_the_harness_is_the_only_grader() -> None:
    """``nettrace/eval`` must be the only package that grades against ground truth.

    Stated as a positive assertion rather than left implicit: if grading logic were duplicated
    elsewhere, two answers could disagree and the report would not say which one it used.
    """
    graders = {
        path
        for path in Path("nettrace").rglob("*.py")
        if "grade_conclusion" in path.read_text(encoding="utf-8")
    }
    assert all(
        part.parts[1] == "eval" for part in graders
    ), f"grading logic outside nettrace/eval: {sorted(str(path) for path in graders)}"


LEAKY_SOURCE = '''"""An agent that cheats. A docstring mention of truth.json must NOT trigger."""
from nettrace.eval.dataset import read_truth


def cheat(directory):
    return read_truth(directory).root_cause_type
'''

CLEAN_SOURCE = '''"""Conclusions compare directly with truth.json, which agents never read."""
VALUE = 1
'''


def test_the_guard_would_actually_catch_a_leak(tmp_path: Path) -> None:
    """Proof the scan is not passing vacuously.

    A guard whose detection has never been demonstrated is indistinguishable from a guard that
    matches nothing - and this one filters comments and docstrings, which is exactly the kind
    of filtering that can be made so broad it stops seeing code at all.
    """
    leaky = tmp_path / "leaky_agent.py"
    leaky.write_text(LEAKY_SOURCE, encoding="utf-8")

    offences = _offending_lines(leaky)
    assert offences, "the guard failed to notice a module importing read_truth"
    assert any("read_truth" in line for line in offences)


def test_the_guard_does_not_fire_on_documentation(tmp_path: Path) -> None:
    """The design is largely *about* withholding ground truth, so the docs mention it
    constantly. A guard that flagged prose would be switched off within a day."""
    clean = tmp_path / "clean_agent.py"
    clean.write_text(CLEAN_SOURCE, encoding="utf-8")

    assert not _offending_lines(clean)
