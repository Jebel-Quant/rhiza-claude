#!/usr/bin/env python3
"""The pytest floor, and how to raise a requirement to it.

One definition of the minimum, shared by `_skeleton_python` (behind `/rhiza:init`) and
`set_pytest_floor` (behind `/rhiza:update`), so the two commands cannot disagree.

Only ``[dependency-groups]`` is read. That is where the template's pyproject gate wants
pytest, and a requirement in ``[project].dependencies`` is published metadata whose
bounds are a decision about the project's users, not its test run.

A **bound** is raised; a **ceiling** is not. ``pytest>=8.0`` says nothing against 9, but
``pytest<9`` or ``pytest==8.4.2`` was written to keep 9 out, so it is reported and left.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _rhiza_toml import rejoin, table_span  # noqa: E402

PYTEST_FLOOR = "9.0"

_TABLE = "dependency-groups"
_QUOTED = r'"(?:\\.|[^"\\])*"|\'[^\']*\''
# Everything that must not be read as a requirement comes first, so it is consumed whole:
# an `include-group` value, a quoted key, a comment. Only group 1 is a requirement.
_TOKEN = re.compile(
    rf"""["']?include-group["']?\s*=\s*(?:{_QUOTED})|(?:{_QUOTED})\s*=|#.*|({_QUOTED})"""
)
_REQUIREMENT = re.compile(r"(pytest(?:\s*\[[^\]]*\])?)\s*([<>=!~][^;]*?)?(\s*;.*)?", re.IGNORECASE)
_CLAUSE = re.compile(r"\s*(===|==|~=|!=|<=|>=|<|>)\s*(\d+(?:\.\d+)*)")


def _release(version: str) -> tuple[int, ...]:
    """Return *version* as a comparable tuple, padded so ``9`` equals ``9.0.0``.

    >>> _release("9") == _release("9.0.0")
    True
    """
    parts = [int(part) for part in version.split(".")]
    return tuple(parts + [0] * (3 - len(parts)))


def _excludes_floor(operator: str, version: tuple[int, ...]) -> bool:
    """Does a clause that is not itself at the floor rule the floor out?"""
    floor = _release(PYTEST_FLOOR)
    if operator == "<":
        return version <= floor
    return operator in {"<=", "==", "===", "~="} and version < floor


def _raise_specifier(specifier: str) -> str | None:
    """Return *specifier* demanding the floor, or None when one of its clauses forbids it.

    >>> _raise_specifier(">=8.0,!=9.0.1"), _raise_specifier(">=9.1"), _raise_specifier("<9")
    ('>=9.0,!=9.0.1', '>=9.1', None)
    """
    clauses = [clause.strip() for clause in specifier.split(",") if clause.strip()]
    parsed = [(m[1], _release(m[2])) for clause in clauses if (m := _CLAUSE.match(clause))]
    if any(_excludes_floor(operator, version) for operator, version in parsed):
        return None
    lower = {">=", ">", "==", "===", "~="}
    if any(op in lower and version >= _release(PYTEST_FLOOR) for op, version in parsed):
        return specifier
    return ",".join([f">={PYTEST_FLOOR}", *(c for c in clauses if not c.startswith(">"))])


def raise_requirement(requirement: str) -> str | None:
    """Return *requirement* with its pytest bound raised, or None when a ceiling forbids it.

    Anything that is not pytest, or already demands the floor, comes back unchanged.

    >>> raise_requirement("pytest>=8.0")
    'pytest>=9.0'
    >>> raise_requirement("pytest[testing]>=7,<10; python_version > '3.10'")
    "pytest[testing]>=9.0,<10; python_version > '3.10'"
    >>> raise_requirement("pytest>=9.1"), raise_requirement("pytest-cov>=5.0")
    ('pytest>=9.1', 'pytest-cov>=5.0')
    >>> raise_requirement("pytest>=8,<9") is None
    True
    """
    match = _REQUIREMENT.fullmatch(requirement.strip())
    if match is None:
        return requirement
    specifier = match[2] or ""
    wanted = _raise_specifier(specifier)
    if wanted is None or wanted == specifier:
        return None if wanted is None else requirement
    return f"{match[1]}{wanted}{match[3] or ''}"


def raise_pytest_floor(text: str) -> tuple[str, list[str], list[str]]:
    r"""Raise every pytest bound in *text*'s ``[dependency-groups]`` to the floor.

    Returns ``(new_text, raised, held)``: the requirements rewritten, and those left alone
    because they cap or pin pytest below the floor. Both list the original spelling.

    >>> new, raised, held = raise_pytest_floor('[dependency-groups]\ntest = ["pytest>=8.0"]\n')
    >>> print(new, end="")
    [dependency-groups]
    test = ["pytest>=9.0"]
    >>> raised, held
    (['pytest>=8.0'], [])
    """
    raised: list[str] = []
    held: list[str] = []

    def _rewrite(match: re.Match[str]) -> str:
        """Return the replacement for one token, recording what happened to it."""
        if match[1] is None:
            return match[0]
        quote, requirement = match[1][0], match[1][1:-1]
        wanted = raise_requirement(requirement)
        if wanted is None:
            held.append(requirement)
        elif wanted != requirement:
            raised.append(requirement)
            return f"{quote}{wanted}{quote}"
        return match[0]

    lines = text.splitlines()
    span = table_span(lines, _TABLE)
    if span is None:
        return text, raised, held
    for i in range(span[0] + 1, span[1]):
        lines[i] = _TOKEN.sub(_rewrite, lines[i])
    return (rejoin(text, lines) if raised else text), raised, held


def held_note(requirement: str) -> str:
    """Return the line telling a user that *requirement* was left below the floor.

    >>> held_note("pytest<9")
    "pyproject.toml: 'pytest<9' keeps pytest below 9.0 — left alone, lift it by hand"
    """
    return (
        f"pyproject.toml: {requirement!r} keeps pytest below {PYTEST_FLOOR} "
        "— left alone, lift it by hand"
    )
