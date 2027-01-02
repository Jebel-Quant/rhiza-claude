"""Tests for snapshot materialisation (`scripts/_rhiza_snapshot.py`).

Turning a template ref into a flat directory at destination paths — the input both
sides of the three-way merge are built from.
"""

from __future__ import annotations

from pathlib import Path

import _rhiza_snapshot as snapshot
import pytest
from _rhiza_common import SyncError


def test_remap_path_exact_prefix_and_none() -> None:
    assert snapshot._remap_path("a.txt", {"a.txt": "b.txt"}) == "b.txt"
    assert snapshot._remap_path("dir/x.txt", {"dir/": "out"}) == "out/x.txt"
    assert snapshot._remap_path("bundles/core/f", {"bundles/core/": ""}) == "f"
    assert snapshot._remap_path("unmapped.txt", {"a": "b"}) == "unmapped.txt"


# --- symlinks ----------------------------------------------------------------


def _symlink(link: Path, to: Path | str, *, directory: bool = False) -> None:
    """Create *link* pointing at *to*, skipping where the platform won't allow it."""
    try:
        link.symlink_to(to, target_is_directory=directory)
    except OSError as exc:  # pragma: no cover - Windows without the privilege
        pytest.skip(f"symlinks unavailable: {exc}")


@pytest.fixture
def clone(tmp_path: Path) -> Path:
    """A template clone holding `docs/real.md`, beside a private directory outside it."""
    (tmp_path / "private").mkdir()
    (tmp_path / "private" / "key.txt").write_text("secret", encoding="utf-8")
    (tmp_path / "clone" / "docs").mkdir(parents=True)
    (tmp_path / "clone" / "docs" / "real.md").write_text("real", encoding="utf-8")
    return tmp_path / "clone"


def _prepare(clone: Path, include: list[str], *excludes: str) -> dict[str, str]:
    """Snapshot *include* from *clone*; return the resulting tree as path -> text."""
    out = clone.parent / "snapshot"
    files = snapshot.prepare_snapshot(clone, include, set(excludes), out, {})
    return {rel.as_posix(): (out / rel).read_text(encoding="utf-8") for rel in files}


@pytest.mark.parametrize("include", ["docs", "docs/link"])
@pytest.mark.parametrize("target", ["private/key.txt", "private"])
def test_a_symlink_leading_outside_the_clone_is_refused(clone, include, target):
    outside = clone.parent / target
    _symlink(clone / "docs" / "link", outside, directory=outside.is_dir())

    with pytest.raises(SyncError, match="'docs/link'.*leads outside the template"):
        _prepare(clone, [include])

    snapshotted = [p for p in (clone.parent / "snapshot").rglob("*") if p.is_file()]
    assert all(p.read_text(encoding="utf-8") != "secret" for p in snapshotted)


def test_an_excluded_symlink_leading_outside_does_not_stop_the_sync(clone):
    _symlink(clone / "docs" / "link", clone.parent / "private", directory=True)
    assert _prepare(clone, ["docs"], "docs/link") == {"docs/real.md": "real"}


def test_symlinks_inside_the_clone_are_followed(clone):
    _symlink(clone / "docs" / "alias.md", "real.md")
    _symlink(clone / "manual", "docs", directory=True)
    assert _prepare(clone, ["docs/alias.md", "manual"]) == {
        "docs/alias.md": "real",
        "manual/real.md": "real",
        "manual/alias.md": "real",
    }
