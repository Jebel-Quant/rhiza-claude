"""Tests for the shared pytest floor (`scripts/_rhiza_pytest.py`)."""

from __future__ import annotations

import tomllib

import _rhiza_pytest as rp
import pytest


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("pytest", "pytest>=9.0"),
        ("pytest>=8.0", "pytest>=9.0"),
        ("pytest >= 8.0", "pytest>=9.0"),
        ("pytest>8", "pytest>=9.0"),
        ("pytest>=8,<10", "pytest>=9.0,<10"),
        ("pytest<=9.0", "pytest>=9.0,<=9.0"),
        ("pytest!=8.1", "pytest>=9.0,!=8.1"),
        ("pytest[testing]>=7 ; python_version > '3.10'",
         "pytest[testing]>=9.0 ; python_version > '3.10'"),
    ],
)  # fmt: skip
def test_a_low_bound_is_raised(before, after):
    assert rp.raise_requirement(before) == after


@pytest.mark.parametrize(
    "requirement",
    ["pytest>=9", "pytest>=9.0.1,<10", "pytest==9.2.0", "pytest==9.*", "pytest~=9.0",
     "pytest-cov>=5.0", "pytest_mock", "pytest @ https://example.com/pytest.whl", "ruff"],
)  # fmt: skip
def test_a_satisfied_or_unrelated_requirement_is_unchanged(requirement):
    assert rp.raise_requirement(requirement) == requirement


@pytest.mark.parametrize(
    "requirement",
    ["pytest<9", "pytest>=8,<9.0.0", "pytest<=8.4", "pytest==8.4.2", "pytest===8.4.2",
     "pytest==8.*", "pytest~=8.0"],
)  # fmt: skip
def test_a_ceiling_below_the_floor_is_held(requirement):
    assert rp.raise_requirement(requirement) is None


def test_only_requirements_in_dependency_groups_are_touched():
    text = """\
[project]
dependencies = ["pytest>=7"]

[dependency-groups]
"pytest" = ['pytest>=8']  # was "pytest>=7"
test = [
    # "pytest>=6"
    "pytest>=8.0",
    "pytest-cov>=5.0",
    { include-group = "pytest" },
]
old = ["pytest<9"]

[tool.demo]
needs = ["pytest>=7"]
"""
    out, raised, held = rp.raise_pytest_floor(text)
    assert raised == ["pytest>=8", "pytest>=8.0"]
    assert held == ["pytest<9"]
    assert out == text.replace("'pytest>=8'", "'pytest>=9.0'").replace(
        '"pytest>=8.0"', '"pytest>=9.0"'
    )
    tomllib.loads(out)
    assert rp.raise_pytest_floor(out) == (out, [], ["pytest<9"])


def test_no_dependency_groups_is_a_no_op():
    text = '[project]\nname = "demo"'
    assert rp.raise_pytest_floor(text) == (text, [], [])


def test_the_held_note_names_the_requirement():
    assert "'pytest<9'" in rp.held_note("pytest<9")
