"""Tests for renaming secrets in synced workflows (`scripts/_rhiza_secrets.py`)."""

from __future__ import annotations

from pathlib import Path

import _rhiza_secrets as secrets
import pytest
from _rhiza_common import SyncError

MAPPING = {"SETUP": "MOSEKLM_LICENSE"}
CALLED = "on:\n  workflow_call:\n    secrets:\n      SETUP:\n        required: false\n"


@pytest.mark.parametrize(
    ("value", "match"),
    [
        (["SETUP"], "must map .* got list"),
        ("SETUP", "must map .* got str"),
        ({"SETUP": None}, "None is not a secret name"),
        ({"SETUP": 1}, "1 is not a secret name"),
        ({"SETUP": "MY-SECRET"}, "'MY-SECRET' is not a secret name"),
        ({"SETUP": "1ST"}, "'1ST' is not a secret name"),
        ({"SETUP": "X }} && ${{ secrets.Y"}, "is not a secret name"),
        ({"SETUP": "X\n"}, "is not a secret name"),
        ({"A.B": "X"}, "'A.B' is not a secret name"),
        ({"SETUP": "github_token"}, "'github_token' is reserved"),
        ({"GITHUB_TOKEN": "X"}, "'GITHUB_TOKEN' is reserved"),
    ],
)
def test_parse_refuses_what_is_not_a_secret_name(value: object, match: str) -> None:
    with pytest.raises(ValueError, match=match):
        secrets.parse_secrets(value)


def test_recorded_secrets(tmp_path: Path) -> None:
    lock = tmp_path / "template.lock"
    assert secrets.recorded_secrets(lock) == {}
    lock.write_text("sha: abc\n", encoding="utf-8")
    assert secrets.recorded_secrets(lock) == {}
    lock.write_text("secrets:\n  SETUP: MOSEKLM_LICENSE\n", encoding="utf-8")
    assert secrets.recorded_secrets(lock) == MAPPING
    lock.write_text("secrets: broken\n", encoding="utf-8")
    assert secrets.recorded_secrets(lock) == {}


@pytest.mark.parametrize(
    "text",
    [
        "${{ secrets.SETUP_TOKEN }}",
        "${{ secrets.MY_SETUP }}",
        "${{ mysecrets.SETUP }}",
        "${{ secrets.SETUP-X }}",
        "# secrets.SETUP is described here",
    ],
)
def test_other_text_is_left_alone(text: str) -> None:
    assert secrets.rename_in_text(text, MAPPING) == (text, set())


def test_an_empty_mapping_changes_nothing() -> None:
    assert secrets.rename_in_text("${{ secrets.SETUP }}", {}) == ("${{ secrets.SETUP }}", set())


def test_a_lookup_inside_a_longer_expression_is_renamed() -> None:
    text, _ = secrets.rename_in_text("${{ secrets.SETUP || env.SETUP }}", MAPPING)
    assert text == "${{ secrets.MOSEKLM_LICENSE || env.SETUP }}"


def test_names_can_be_swapped() -> None:
    text, found = secrets.rename_in_text("${{ secrets.A }} ${{ secrets.B }}", {"A": "B", "B": "A"})
    assert text == "${{ secrets.B }} ${{ secrets.A }}"
    assert found == {"A", "B"}


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_a_callable_workflow_takes_both_names(newline: str) -> None:
    called = CALLED.replace("\n", newline)
    text, _ = secrets.rename_in_text(called + "${{ secrets.SETUP }}", MAPPING)
    declared = "      MOSEKLM_LICENSE:\n        required: false\n      SETUP:\n".replace(
        "\n", newline
    )
    expected = called.replace(f"      SETUP:{newline}", declared)
    assert text == expected + "${{ (secrets.MOSEKLM_LICENSE || secrets.SETUP) }}"


def test_a_name_is_declared_once() -> None:
    called = CALLED + "      OTHER:\n        required: false\n"
    text, _ = secrets.rename_in_text(
        called + "${{ secrets.SETUP }} ${{ secrets.OTHER }}", {"SETUP": "MINE", "OTHER": "MINE"}
    )
    assert text.count("      MINE:\n") == 1


def test_a_callable_workflow_that_reads_no_mapped_secret_is_unchanged() -> None:
    assert secrets.rename_in_text(CALLED, MAPPING) == (CALLED, set())


def test_a_callable_workflow_that_does_not_declare_the_secret_has_no_fallback() -> None:
    called = CALLED.replace("SETUP", "OTHER")
    text, _ = secrets.rename_in_text(called + "${{ secrets.SETUP }}", MAPPING)
    assert text == called + "${{ secrets.MOSEKLM_LICENSE }}"


def test_only_workflows_are_renamed(tmp_path: Path) -> None:
    line = b"x: ${{ secrets.SETUP }}\r\n"
    names = [".github/workflows/a.yml", ".github/workflows/b.yaml"]
    others = [".github/workflows/c.md", ".github/workflows/sub/d.yml", "e.yml"]
    for name in names + others:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(line)
    files = [Path(name) for name in names + others]

    assert secrets.rename_secrets(tmp_path, files, {**MAPPING, "TYPO": "X"}) == {"TYPO"}
    for name in names:
        assert (tmp_path / name).read_bytes() == b"x: ${{ secrets.MOSEKLM_LICENSE }}\r\n"
    for name in others:
        assert (tmp_path / name).read_bytes() == line


def test_without_a_mapping_no_file_is_read(tmp_path: Path) -> None:
    assert secrets.rename_secrets(tmp_path, [Path(".github/workflows/gone.yml")], {}) == set()


def test_require_used() -> None:
    secrets.require_used(set())
    with pytest.raises(SyncError, match="no synced workflow reads: A, B"):
        secrets.require_used({"B", "A"})
