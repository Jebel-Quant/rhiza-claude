"""Integration tests for `scripts/sync.py`, driving the real `git` binary.

These build throwaway template + downstream repos on disk (cloned over local
`file`/path remotes) and run the actual sync, so the 3-way merge, sparse
checkout, lock writing, and orphan cleanup are exercised end-to-end. Only error
branches that real git will not reach on demand are left to `test_sync_branches`.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import sync
from _rhiza_yaml import load_yaml
from conftest import Repo

pytestmark = pytest.mark.usefixtures("hermetic_git")


def _template(make_repo: Any, files: dict[str, str]) -> Repo:
    """Create an include-mode template repo committed at v1 with *files*."""
    tmpl = make_repo("tmpl")
    for rel, content in files.items():
        tmpl.write(rel, content)
    tmpl.commit("v1")
    return tmpl


def _project(make_repo: Any, template: Repo, body_lines: list[str]) -> Repo:
    """Create a downstream repo whose template.yml points at *template*."""
    proj = make_repo("proj")
    # `.as_posix()`, not `str()`: a double-quoted YAML scalar processes escapes, so a
    # Windows path lands as `repository: "C:\Users\..."` and `\U` is read as the start of
    # an 8-hex-digit escape. The repo under test never sees a backslash path in the wild —
    # `repository` is `owner/repo` or a URL — so this is the fixture's problem to solve,
    # and forward slashes are what a local template path would look like anyway.
    body = f'repository: "{template.path.as_posix()}"\nref: main\n' + "\n".join(body_lines) + "\n"
    proj.write(".rhiza/template.yml", body)
    proj.commit("init")
    return proj


def _include(*paths: str) -> list[str]:
    """Return template.yml lines for an ``include:`` block."""
    return ["include:", *(f"  - {p}" for p in paths)]


# --- first sync ---------------------------------------------------------------


def test_first_sync_copies_all_files(make_repo: Any) -> None:
    tmpl = _template(make_repo, {"Makefile": "all:\n", "docs/g.md": "hi\n"})
    proj = _project(make_repo, tmpl, _include("Makefile", "docs"))
    assert sync.sync(proj.path, "main") == sync.EXIT_OK
    assert proj.read("Makefile") == "all:\n"
    assert proj.read("docs/g.md") == "hi\n"


def test_first_sync_writes_lock(make_repo: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sync, "_now", lambda: "2026-01-02T03:04:05Z")
    tmpl = _template(make_repo, {"Makefile": "all:\n"})
    proj = _project(make_repo, tmpl, _include("Makefile"))
    sync.sync(proj.path, "main")
    lock = load_yaml(proj.path / ".rhiza" / "template.lock")
    assert lock["ref"] == "main"
    assert lock["files"] == ["Makefile"]
    assert lock["synced_at"] == "2026-01-02T03:04:05Z"
    assert lock["strategy"] == "merge"


@pytest.mark.parametrize("existing", ["upstream\n", "locally owned\n"])
def test_first_sync_refuses_unmanaged_file(
    make_repo: Any, capsys: pytest.CaptureFixture[str], existing: str
) -> None:
    tmpl = _template(make_repo, {"Makefile": "upstream\n", "docs/guide.md": "guide\n"})
    proj = _project(make_repo, tmpl, _include("Makefile", "docs"))
    proj.write("Makefile", existing)
    proj.commit("add local Makefile")

    assert sync.sync(proj.path, "main") == sync.EXIT_ERROR
    assert proj.read("Makefile") == existing
    assert not proj.exists("docs/guide.md")
    assert not proj.exists(".rhiza/template.lock")
    output = capsys.readouterr().err
    assert "conflict: Makefile — unmanaged file" in output
    assert "No template files or lock were written." in output


def test_first_sync_reports_all_unmanaged_files_before_writing(
    make_repo: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    tmpl = _template(make_repo, {"a.txt": "upstream a\n", "b.txt": "upstream b\n", "c.txt": "c\n"})
    proj = _project(make_repo, tmpl, _include("a.txt", "b.txt", "c.txt"))
    proj.write("a.txt", "local a\n")
    proj.write("b.txt", "local b\n")
    proj.commit("add local files")

    assert sync.sync(proj.path, "main") == sync.EXIT_ERROR
    assert proj.read("a.txt") == "local a\n"
    assert proj.read("b.txt") == "local b\n"
    assert not proj.exists("c.txt")
    output = capsys.readouterr().err
    assert "conflict: a.txt — unmanaged file" in output
    assert "conflict: b.txt — unmanaged file" in output


def test_first_sync_refuses_unmanaged_directory_collision(
    make_repo: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    tmpl = _template(make_repo, {"Makefile": "upstream\n"})
    proj = _project(make_repo, tmpl, _include("Makefile"))
    proj.write("Makefile/owned.txt", "local\n")
    proj.commit("add local directory")

    assert sync.sync(proj.path, "main") == sync.EXIT_ERROR
    assert proj.read("Makefile/owned.txt") == "local\n"
    assert "conflict: Makefile — unmanaged directory" in capsys.readouterr().err


def test_first_sync_refuses_unmanaged_parent_file(
    make_repo: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    tmpl = _template(make_repo, {"docs/guide.md": "guide\n"})
    proj = _project(make_repo, tmpl, _include("docs"))
    proj.write("docs", "local file\n")
    proj.commit("add local file")

    assert sync.sync(proj.path, "main") == sync.EXIT_ERROR
    assert proj.read("docs") == "local file\n"
    assert (
        "conflict: docs — unmanaged file blocks the template directory" in capsys.readouterr().err
    )


# --- incremental merge --------------------------------------------------------


def _first_synced(
    make_repo: Any, v1_files: dict[str, str], include: list[str]
) -> tuple[Repo, Repo]:
    """First-sync a project and commit it, ready for an incremental sync."""
    tmpl = _template(make_repo, v1_files)
    proj = _project(make_repo, tmpl, _include(*include))
    sync.sync(proj.path, "main")
    proj.commit("first sync")
    return tmpl, proj


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="git checks a symlink out as a text file there, so there is none to follow",
)
def test_a_template_symlink_leading_outside_writes_nothing(
    make_repo: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("secret", encoding="utf-8")
    template = _template(make_repo, {"a.txt": "a\n"})
    (template.path / "notes.txt").symlink_to(secret)
    template.commit()
    proj = _project(make_repo, template, _include("a.txt", "notes.txt"))

    assert sync.main([str(proj.path)]) == 2

    assert "'notes.txt'" in capsys.readouterr().err
    assert not (proj.path / "a.txt").exists()
    assert not (proj.path / "notes.txt").exists()
    assert not (proj.path / ".rhiza" / "template.lock").exists()


def test_incremental_clean_apply(make_repo: Any) -> None:
    # A change far from any local edit applies cleanly via git apply -3.
    body = "".join(f"line{n}\n" for n in range(1, 21))
    tmpl, proj = _first_synced(make_repo, {"f.txt": body}, ["f.txt"])
    tmpl.write("f.txt", body.replace("line1\n", "CHANGED\n"))
    tmpl.commit("v2")
    proj.write("f.txt", body.replace("line20\n", "LOCAL\n"))  # far from line1
    proj.commit("local edit")
    assert sync.sync(proj.path, "main") == sync.EXIT_OK
    merged = proj.read("f.txt")
    assert "CHANGED\n" in merged and "LOCAL\n" in merged
    assert "<<<<<<<" not in merged


def test_incremental_conflict_marks_and_exits_one(
    make_repo: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    tmpl, proj = _first_synced(make_repo, {"f.txt": "l1\nl2\nl3\n"}, ["f.txt"])
    tmpl.write("f.txt", "UPSTREAM\nl2\nl3\n")
    tmpl.commit("v2")
    proj.write("f.txt", "LOCAL\nl2\nl3\n")  # same line as upstream -> conflict
    proj.commit("local edit")
    assert sync.sync(proj.path, "main") == sync.EXIT_CONFLICTS
    assert "<<<<<<<" in proj.read("f.txt")
    assert "Conflicts remain" in capsys.readouterr().err


def test_a_locally_modified_binary_fails_the_sync_by_name(
    make_repo: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """A binary collision leaves no marker, so the report has to name the file itself.

    `git merge-file` refuses binary input. The file is left exactly as the user had it —
    overwriting would lose work — but that means `grep '<<<<<<<'` finds nothing, and a
    silent exit 1 would send the user looking for a conflict that isn't there.
    """
    tmpl, proj = _first_synced(make_repo, {"logo.png": "BASE\x00\x01"}, ["logo.png"])
    tmpl.write("logo.png", "UPSTREAM\x00\x02")
    tmpl.commit("v2")
    proj.write("logo.png", "LOCAL\x00\x03")
    proj.commit("local binary edit")

    assert sync.sync(proj.path, "main") == sync.EXIT_CONFLICTS
    assert proj.read("logo.png") == "LOCAL\x00\x03", "the local binary was clobbered"
    assert "cannot merge: logo.png" in capsys.readouterr().err


def test_upstream_added_file_appears(make_repo: Any) -> None:
    tmpl, proj = _first_synced(make_repo, {"a.txt": "a\n"}, ["a.txt", "b.txt"])
    tmpl.write("b.txt", "brand new\n")
    tmpl.commit("v2")
    assert sync.sync(proj.path, "main") == sync.EXIT_OK
    assert proj.read("b.txt") == "brand new\n"


def test_upstream_added_file_refuses_unmanaged_target(
    make_repo: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    tmpl, proj = _first_synced(make_repo, {"a.txt": "a\n"}, ["a.txt", "new.txt"])
    proj.write("new.txt", "local file\n")
    proj.commit("add local file")
    tmpl.write("new.txt", "upstream file\n")
    tmpl.commit("add new template file")

    assert sync.sync(proj.path, "main") == sync.EXIT_ERROR
    assert proj.read("new.txt") == "local file\n"
    assert proj.read("a.txt") == "a\n"
    assert "conflict: new.txt — unmanaged file" in capsys.readouterr().err


def test_adding_bundle_refuses_unmanaged_target(
    make_repo: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    bundles = (
        "bundles:\n  core:\n    required: true\n  publisher:\n"
        "profiles:\n  basic:\n    bundles:\n      - core\n"
        "  full:\n    bundles:\n      - core\n      - publisher\n"
    )
    action_path = ".github/actions/release-publish/action.yml"
    tmpl = _bundles_template(
        make_repo,
        bundles,
        {
            "bundles/core/Makefile": "all:\n",
            f"bundles/publisher/{action_path}": "name: Publisher\n",
        },
    )
    proj = _project(make_repo, tmpl, ["profiles:", "  - basic"])
    assert sync.sync(proj.path, "main") == sync.EXIT_OK
    proj.commit("first sync")
    proj.write(action_path, "name: Locally owned\n")
    proj.commit("add local action")
    _retarget(proj, tmpl, ["profiles:", "  - full"])

    assert sync.sync(proj.path, "main") == sync.EXIT_ERROR
    assert proj.read(action_path) == "name: Locally owned\n"
    assert "conflict: .github/actions/release-publish/action.yml — unmanaged file" in (
        capsys.readouterr().err
    )
    assert sync.sync(proj.path, "main", adopt_unmanaged=True) == sync.EXIT_OK
    assert proj.read(action_path) == "name: Publisher\n"


def test_new_file_in_selected_bundle_refuses_unmanaged_target(
    make_repo: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    bundles = (
        "bundles:\n  core:\n    required: true\nprofiles:\n  std:\n    bundles:\n      - core\n"
    )
    tmpl = _bundles_template(make_repo, bundles, {"bundles/core/Makefile": "all:\n"})
    proj = _project(make_repo, tmpl, ["profiles:", "  - std"])
    assert sync.sync(proj.path, "main") == sync.EXIT_OK
    proj.commit("first sync")
    proj.write("new-tool.sh", "local\n")
    proj.commit("add local file")
    tmpl.write("bundles/core/new-tool.sh", "upstream\n")
    tmpl.commit("add bundle file")

    assert sync.sync(proj.path, "main") == sync.EXIT_ERROR
    assert proj.read("new-tool.sh") == "local\n"
    assert "conflict: new-tool.sh — unmanaged file" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("upstream_name", "local_name"),
    [("action.yml", "action.yaml"), ("action.yaml", "action.yml")],
)
def test_unmanaged_action_metadata_alias_refuses_sync(
    make_repo: Any,
    capsys: pytest.CaptureFixture[str],
    upstream_name: str,
    local_name: str,
) -> None:
    action_dir = Path(".github/actions/release-publish")
    upstream_path = action_dir / upstream_name
    local_path = action_dir / local_name
    tmpl = _template(make_repo, {upstream_path.as_posix(): "name: Upstream\n"})
    proj = _project(make_repo, tmpl, _include(upstream_path.as_posix()))
    proj.write(local_path.as_posix(), "name: Local\n")
    proj.commit("add local action metadata")

    assert sync.sync(proj.path, "main") == sync.EXIT_ERROR
    assert proj.read(local_path.as_posix()) == "name: Local\n"
    assert not proj.exists(upstream_path.as_posix())
    assert f"conflict: {local_path.as_posix()} — unmanaged file aliases" in (
        capsys.readouterr().err
    )


def test_explicit_adoption_replaces_and_tracks_unmanaged_file(make_repo: Any) -> None:
    tmpl = _template(make_repo, {"Makefile": "all: v1\n"})
    proj = _project(make_repo, tmpl, _include("Makefile"))
    proj.write("Makefile", "local version\n")
    proj.commit("add local Makefile")

    assert sync.sync(proj.path, "main", adopt_unmanaged=True) == sync.EXIT_OK
    assert proj.read("Makefile") == "all: v1\n"
    lock = load_yaml(proj.path / ".rhiza" / "template.lock")
    assert lock["files"] == ["Makefile"]
    proj.commit("adopt template file")

    tmpl.write("Makefile", "all: v2\n")
    tmpl.commit("update template")
    assert sync.sync(proj.path, "main") == sync.EXIT_OK
    assert proj.read("Makefile") == "all: v2\n"


def test_explicit_adoption_unlinks_symlink_before_copying(
    make_repo: Any,
) -> None:
    tmpl = _template(make_repo, {"Makefile": "upstream\n"})
    proj = _project(make_repo, tmpl, _include("Makefile"))
    link_target = proj.path / "local.txt"
    link_target.write_text("local\n", encoding="utf-8")
    link = proj.path / "Makefile"
    try:
        link.symlink_to(link_target)
    except (NotImplementedError, OSError):
        pytest.skip("symlinks are unavailable")
    proj.commit("add local symlink")

    assert sync.sync(proj.path, "main", adopt_unmanaged=True) == sync.EXIT_OK
    assert not link.is_symlink()
    assert proj.read("Makefile") == "upstream\n"
    assert link_target.read_text(encoding="utf-8") == "local\n"


def test_explicit_adoption_replaces_unmanaged_action_alias(make_repo: Any) -> None:
    action_dir = Path(".github/actions/release-publish")
    upstream_path = action_dir / "action.yml"
    local_path = action_dir / "action.yaml"
    tmpl = _template(make_repo, {upstream_path.as_posix(): "name: Upstream\n"})
    proj = _project(make_repo, tmpl, _include(upstream_path.as_posix()))
    proj.write(local_path.as_posix(), "name: Local\n")
    proj.commit("add local action metadata")

    assert sync.sync(proj.path, "main", adopt_unmanaged=True) == sync.EXIT_OK
    assert proj.read(upstream_path.as_posix()) == "name: Upstream\n"
    assert not proj.exists(local_path.as_posix())
    lock = load_yaml(proj.path / ".rhiza" / "template.lock")
    assert lock["files"] == [upstream_path.as_posix()]


def test_adoption_refuses_to_replace_unmanaged_directory(
    make_repo: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    tmpl = _template(make_repo, {"Makefile": "upstream\n", "docs/guide.md": "guide\n"})
    proj = _project(make_repo, tmpl, _include("Makefile", "docs"))
    proj.write("Makefile/owned.txt", "local\n")
    proj.commit("add local directory")

    assert sync.sync(proj.path, "main", adopt_unmanaged=True) == sync.EXIT_ERROR
    assert proj.read("Makefile/owned.txt") == "local\n"
    assert not proj.exists("docs/guide.md")
    assert not proj.exists(".rhiza/template.lock")
    output = capsys.readouterr().err
    assert "unmanaged directory" in output
    assert "No template files or lock were written." in output


def test_upstream_deleted_file_removed(make_repo: Any) -> None:
    tmpl, proj = _first_synced(make_repo, {"a.txt": "a\n", "b.txt": "b\n"}, ["a.txt", "b.txt"])
    (tmpl.path / "b.txt").unlink()
    tmpl.commit("v2 drop b")
    assert sync.sync(proj.path, "main") == sync.EXIT_OK
    assert not proj.exists("b.txt")


# --- orphan cleanup + excludes ------------------------------------------------


def _retarget(proj: Repo, template: Repo, body_lines: list[str]) -> None:
    """Rewrite the project's template.yml and commit it."""
    # `.as_posix()`, not `str()`: a double-quoted YAML scalar processes escapes, so a
    # Windows path lands as `repository: "C:\Users\..."` and `\U` is read as the start of
    # an 8-hex-digit escape. The repo under test never sees a backslash path in the wild —
    # `repository` is `owner/repo` or a URL — so this is the fixture's problem to solve,
    # and forward slashes are what a local template path would look like anyway.
    body = f'repository: "{template.path.as_posix()}"\nref: main\n' + "\n".join(body_lines) + "\n"
    proj.write(".rhiza/template.yml", body)
    proj.commit("retarget")


def test_orphan_dropped_from_include_is_removed(make_repo: Any) -> None:
    # b.txt is synced, then dropped from the include list -> orphan-cleaned.
    tmpl = _template(make_repo, {"a.txt": "a\n", "b.txt": "b\n"})
    proj = _project(make_repo, tmpl, _include("a.txt", "b.txt"))
    sync.sync(proj.path, "main")
    proj.commit("first")
    _retarget(proj, tmpl, _include("a.txt"))
    assert sync.sync(proj.path, "main") == sync.EXIT_OK
    assert proj.exists("a.txt")
    assert not proj.exists("b.txt")


def test_excluded_orphan_is_kept(make_repo: Any) -> None:
    # keep.txt was tracked, then excluded -> not deleted despite leaving the set.
    tmpl = _template(make_repo, {"a.txt": "a\n", "keep.txt": "k\n"})
    proj = _project(make_repo, tmpl, _include("a.txt", "keep.txt"))
    sync.sync(proj.path, "main")
    proj.commit("first")
    _retarget(proj, tmpl, [*_include("a.txt"), "exclude:", "  - keep.txt"])
    assert sync.sync(proj.path, "main") == sync.EXIT_OK
    assert proj.exists("keep.txt")


def test_excluded_file_not_synced(make_repo: Any) -> None:
    tmpl = _template(make_repo, {"a.txt": "a\n", "secret.txt": "s\n"})
    proj = _project(
        make_repo, tmpl, [*_include("a.txt", "secret.txt"), "exclude:", "  - secret.txt"]
    )
    assert sync.sync(proj.path, "main") == sync.EXIT_OK
    assert proj.exists("a.txt")
    assert not proj.exists("secret.txt")


# --- excluding a bundle-sourced file (source != destination) ------------------
#
# The exclusions above are all root-sourced, where source and destination coincide — so
# they passed while `exclude:` was tested against the *source* path, and proved nothing.
# A bundle-sourced exclusion is the case that was broken: the consumer writes the
# destination (`.pre-commit-config.yaml`), the file's source is
# `bundles/core/.pre-commit-config.yaml`, and the two never matched.


def _bundle_excluding(make_repo: Any, *excludes: str) -> tuple[Repo, Repo]:
    """A one-bundle template plus a project on that profile, excluding *excludes*."""
    bundles = (
        "bundles:\n  core:\n    required: true\nprofiles:\n  std:\n    bundles:\n      - core\n"
    )
    tmpl = _bundles_template(
        make_repo,
        bundles,
        {
            "bundles/core/Makefile": "m\n",
            "bundles/core/.pre-commit-config.yaml": "repo: upstream\n",
            "bundles/core/docs/guide.md": "g\n",
        },
    )
    proj = _project(
        make_repo, tmpl, ["profiles:", "  - std", "exclude:", *(f"  - {e}" for e in excludes)]
    )
    return tmpl, proj


def test_a_bundle_sourced_exclusion_is_honoured(make_repo: Any) -> None:
    """The regression: excluding a destination path the bundle prefix hides."""
    _, proj = _bundle_excluding(make_repo, ".pre-commit-config.yaml")
    assert sync.sync(proj.path, "main") == sync.EXIT_OK
    assert proj.read("Makefile") == "m\n", "the rest of the bundle still syncs"
    assert not proj.exists(".pre-commit-config.yaml")


def test_a_bundle_sourced_exclusion_stays_out_of_the_lock(make_repo: Any) -> None:
    """`stage_synced.py` trusts the lock's `files:`, so an excluded path must not appear.

    The invariant the issue asked for, and one every lock written before the fix violated:
    a path cannot be both delivered and excluded.
    """
    _, proj = _bundle_excluding(make_repo, ".pre-commit-config.yaml")
    sync.sync(proj.path, "main")
    lock = load_yaml(proj.path / ".rhiza" / "template.lock")
    assert ".pre-commit-config.yaml" not in lock["files"]
    assert set(lock["files"]) & set(lock["exclude"]) == set()


def test_an_excluded_bundle_file_survives_an_upstream_edit(make_repo: Any) -> None:
    """The case that actually bit: exclusion only matters once upstream edits the file.

    While upstream leaves it alone the merge is a no-op and local content survives, so the
    exclusion *looks* honoured. In `jebel-quant/rhiza-hooks` the upstream edit arrived and
    the sync offered to replace `repo: local` with the self-reference that repo excludes
    the file to avoid.
    """
    tmpl, proj = _bundle_excluding(make_repo, ".pre-commit-config.yaml")
    sync.sync(proj.path, "main")
    proj.write(".pre-commit-config.yaml", "repo: local\n")
    proj.commit("local config")

    tmpl.write("bundles/core/.pre-commit-config.yaml", "repo: upstream-v2\n")
    tmpl.commit("v2")

    assert sync.sync(proj.path, "main") == sync.EXIT_OK
    assert proj.read(".pre-commit-config.yaml") == "repo: local\n"
    assert "<<<<<<<" not in proj.read(".pre-commit-config.yaml")


def test_a_directory_exclusion_covers_the_files_under_it(make_repo: Any) -> None:
    """`exclude: [docs]` names a directory that exists only at the destination.

    Expanding a directory into its files no longer works once matching moves off the
    clone, so this is the prefix-matching half of :func:`is_excluded`.
    """
    _, proj = _bundle_excluding(make_repo, "docs")
    assert sync.sync(proj.path, "main") == sync.EXIT_OK
    assert proj.read("Makefile") == "m\n"
    assert not proj.exists("docs/guide.md")


def test_an_excluded_directory_is_not_orphan_cleaned(make_repo: Any) -> None:
    """A lock predating the fix lists excluded files, which must not read as orphans.

    Without prefix matching in `clean_orphaned_files`, the first sync after upgrading
    would delete the user's own copy of every file under an excluded directory.
    """
    _, proj = _bundle_excluding(make_repo)
    sync.sync(proj.path, "main")
    proj.commit("first sync")
    assert proj.exists("docs/guide.md")

    body = (proj.path / ".rhiza" / "template.yml").read_text(encoding="utf-8")
    proj.write(".rhiza/template.yml", body + "exclude:\n  - docs\n")
    proj.commit("exclude docs")

    assert sync.sync(proj.path, "main") == sync.EXIT_OK
    assert proj.read("docs/guide.md") == "g\n", "the excluded file was orphan-cleaned"


# --- no-op syncs --------------------------------------------------------------


def test_template_unchanged_is_clean(make_repo: Any, capsys: pytest.CaptureFixture[str]) -> None:
    tmpl, proj = _first_synced(make_repo, {"a.txt": "a\n"}, ["a.txt"])
    tmpl.write("README.md", "unrelated\n")  # change something NOT tracked
    tmpl.commit("v2 unrelated")
    assert sync.sync(proj.path, "main") == sync.EXIT_OK
    assert "unchanged" in capsys.readouterr().err


def test_lock_unchanged_skips_write(make_repo: Any, capsys: pytest.CaptureFixture[str]) -> None:
    tmpl, proj = _first_synced(make_repo, {"a.txt": "a\n"}, ["a.txt"])
    sync.sync(proj.path, "main")  # nothing changed upstream -> same lock content
    assert "already up to date" in capsys.readouterr().err


def test_re_syncing_an_unchanged_template_preserves_local_edits(make_repo: Any) -> None:
    """Re-running /update on an unmoved template must not clobber local work.

    `test_lock_unchanged_skips_write` already covers the re-sync path, but only asserts
    the lock is skipped — it would still pass if the file had been overwritten. The
    tree-level property `test_property_re_syncing_the_same_ref_is_a_no_op` covers the
    merge in isolation; this drives the whole pipeline (clone, snapshot, diff, lock) to
    confirm the invariant survives it.
    """
    _tmpl, proj = _first_synced(make_repo, {"a.txt": "upstream\n"}, ["a.txt"])
    proj.write("a.txt", "locally edited\n")
    proj.commit("local edit to a tracked file")

    assert sync.sync(proj.path, "main") == sync.EXIT_OK
    assert proj.read("a.txt") == "locally edited\n"


def test_missing_file_restored(make_repo: Any) -> None:
    tmpl, proj = _first_synced(make_repo, {"a.txt": "a\n"}, ["a.txt"])
    (proj.path / "a.txt").unlink()  # manually delete a tracked file
    proj.commit("remove a")
    assert sync.sync(proj.path, "main") == sync.EXIT_OK
    assert proj.read("a.txt") == "a\n"


# --- profiles / bundles / remap -----------------------------------------------


def _bundles_template(make_repo: Any, bundles_yaml: str, files: dict[str, str]) -> Repo:
    """Build a profiles/bundles template with a template-bundles.yml."""
    tmpl = make_repo("tmpl")
    tmpl.write(".rhiza/template-bundles.yml", bundles_yaml)
    for rel, content in files.items():
        tmpl.write(rel, content)
    tmpl.commit("v1")
    return tmpl


def test_profiles_resolve_and_strip_prefix(make_repo: Any) -> None:
    bundles = (
        "bundles:\n  core:\n    required: true\n  extra:\n    requires: [core]\n"
        "profiles:\n  std:\n    bundles:\n      - core\n      - extra\n"
    )
    tmpl = _bundles_template(
        make_repo, bundles, {"bundles/core/Makefile": "m\n", "bundles/extra/README.md": "r\n"}
    )
    proj = _project(make_repo, tmpl, ["profiles:", "  - std"])
    assert sync.sync(proj.path, "main") == sync.EXIT_OK
    assert proj.read("Makefile") == "m\n"  # bundles/core/ prefix stripped
    assert proj.read("README.md") == "r\n"


def test_path_map_remap(make_repo: Any) -> None:
    bundles = "bundles:\n  cfg:\n    files:\n      - {source: src/tool.cfg, dest: tool.cfg}\n"
    tmpl = _bundles_template(make_repo, bundles, {"src/tool.cfg": "cfg\n"})
    proj = _project(make_repo, tmpl, ["templates:", "  - cfg"])
    assert sync.sync(proj.path, "main") == sync.EXIT_OK
    assert proj.read("tool.cfg") == "cfg\n"
    assert not proj.exists("src/tool.cfg")


def test_hybrid_include_and_templates(make_repo: Any) -> None:
    bundles = "bundles:\n  core:\n    required: true\n"
    tmpl = _bundles_template(
        make_repo, bundles, {"bundles/core/Makefile": "m\n", "extra.txt": "e\n"}
    )
    proj = _project(make_repo, tmpl, ["templates:", "  - core", *_include("extra.txt")])
    assert sync.sync(proj.path, "main") == sync.EXIT_OK
    assert proj.read("Makefile") == "m\n"
    assert proj.read("extra.txt") == "e\n"


# --- merge-file fallback (base blob absent from target) -----------------------


def test_merge_file_fallback_clean(make_repo: Any) -> None:
    # Downstream file diverged from the template base and the pristine base
    # content was never committed here, so `git apply -3` lacks the blob and the
    # `git merge-file` fallback takes over. Non-overlapping edits merge cleanly.
    tmpl = _template(make_repo, {"f.txt": "l1\nl2\nl3\n"})
    base_sha = tmpl.git("rev-parse", "HEAD").stdout.strip()
    tmpl.write("f.txt", "TOP\nl2\nl3\n")  # v2 changes line 1
    tmpl.commit("v2")

    proj = _project(make_repo, tmpl, _include("f.txt"))
    proj.write("f.txt", "l1\nl2\nLOCAL\n")  # diverged on line 3; pristine base never committed
    # `.as_posix()` for the same reason as `_project` above — and the lock is the worse
    # place to get it wrong: an unparseable lock is not an error here, it reads as *no
    # previous sync*, so the file is overwritten wholesale and the local edit this test
    # exists to preserve disappears silently.
    lock = (
        f'sha: {base_sha}\nrepo: "{tmpl.path.as_posix()}"\n'
        "host: github\nref: main\nfiles:\n- f.txt\n"
    )
    proj.write(".rhiza/template.lock", lock)
    proj.commit("diverged")

    assert sync.sync(proj.path, "main") == sync.EXIT_OK
    merged = proj.read("f.txt")
    assert merged == "TOP\nl2\nLOCAL\n"


# --- failure exit codes -------------------------------------------------------


def test_dirty_tree_is_error(make_repo: Any, capsys: pytest.CaptureFixture[str]) -> None:
    tmpl = _template(make_repo, {"a.txt": "a\n"})
    proj = _project(make_repo, tmpl, _include("a.txt"))
    proj.write("uncommitted.txt", "dirty\n")  # not committed
    assert sync.sync(proj.path, "main") == sync.EXIT_ERROR
    assert "not clean" in capsys.readouterr().err


def test_a_directory_outside_git_is_an_error_and_is_left_alone(
    make_repo: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without git there is no history to recover an overwritten file from."""
    tmpl = _template(make_repo, {"a.txt": "upstream\n"})
    target = tmp_path / "not-a-repo"
    (target / ".rhiza").mkdir(parents=True)
    (target / ".rhiza" / "template.yml").write_text(
        f'repository: "{tmpl.path.as_posix()}"\nref: main\ninclude:\n  - a.txt\n',
        encoding="utf-8",
    )

    assert sync.main([str(target)]) == sync.EXIT_ERROR

    assert "not a git repository" in capsys.readouterr().err
    assert not (target / "a.txt").exists()
    assert not (target / ".rhiza" / "template.lock").exists()


def test_main_cli_returns_exit_code(make_repo: Any) -> None:
    tmpl = _template(make_repo, {"a.txt": "a\n"})
    proj = _project(make_repo, tmpl, _include("a.txt"))
    assert sync.main([str(proj.path)]) == sync.EXIT_OK
    assert proj.read("a.txt") == "a\n"


def test_main_cli_explicitly_adopts_unmanaged_files(make_repo: Any) -> None:
    tmpl = _template(make_repo, {"a.txt": "upstream\n"})
    proj = _project(make_repo, tmpl, _include("a.txt"))
    proj.write("a.txt", "local\n")
    proj.commit("add local file")

    assert sync.main([str(proj.path), "--adopt-unmanaged"]) == sync.EXIT_OK
    assert proj.read("a.txt") == "upstream\n"


def test_main_cli_syncerror_is_exit_error(
    make_repo: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    proj = make_repo("proj")
    proj.write(".rhiza/template.yml", "repository: ''\nref: main\ninclude:\n  - x\n")
    proj.commit("init")
    assert sync.main([str(proj.path)]) == sync.EXIT_ERROR
    assert "error:" in capsys.readouterr().err


# --- as_list -----------------------------------------------------------------


# --- Template.git_url ---------------------------------------------------------


# --- load_template -----------------------------------------------------------


# --- bundle path safety + entries ---------------------------------------------


# --- Bundles resolution -------------------------------------------------------


# --- resolve_bundle_names ----------------------------------------------------


# --- _remap_path --------------------------------------------------------------


# --- lock helpers -------------------------------------------------------------


# --- orphan cleanup unlink failure --------------------------------------------


# --- base sha + previously-tracked reads --------------------------------------


# --- main() error translation -------------------------------------------------


def test_main_syncerror(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sync, "sync", lambda *a: (_ for _ in ()).throw(sync.SyncError("boom")))
    assert sync.main(["."]) == sync.EXIT_ERROR
    assert "error: boom" in capsys.readouterr().err


def test_main_called_process_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom(*_a: Any) -> int:
        raise subprocess.CalledProcessError(1, ["git"], b"", b"fatal: nope\n")

    monkeypatch.setattr(sync, "sync", boom)
    assert sync.main(["."]) == sync.EXIT_ERROR
    assert "git failed" in capsys.readouterr().err


def test_main_runtime_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sync, "sync", lambda *a: (_ for _ in ()).throw(RuntimeError("weird")))
    assert sync.main(["."]) == sync.EXIT_ERROR
    assert "error: weird" in capsys.readouterr().err


# --- secrets: the repo's own names ---------------------------------------------

CALLER = ".github/workflows/ci.yml"
_CALLER_TEXT = "jobs:\n  ci:\n    secrets:\n      SETUP: ${{{{ secrets.{} }}}}\n"


def _remap(proj: Repo, *lines: str) -> None:
    """Replace the project's ``secrets:`` block with *lines* and commit."""
    body = proj.read(".rhiza/template.yml").split("secrets:")[0]
    proj.write(".rhiza/template.yml", body + "".join(f"{line}\n" for line in lines))
    proj.commit("change the secret names")


def test_a_mapping_is_written_into_the_workflows_and_the_lock(make_repo: Any) -> None:
    tmpl = _template(make_repo, {CALLER: _CALLER_TEXT.format("SETUP")})
    lines = [*_include(".github"), "secrets:", "  SETUP: MOSEKLM_LICENSE"]
    proj = _project(make_repo, tmpl, lines)
    assert sync.sync(proj.path, "main") == sync.EXIT_OK
    assert proj.read(CALLER) == _CALLER_TEXT.format("MOSEKLM_LICENSE")
    lock = load_yaml(proj.path / ".rhiza" / "template.lock")
    assert lock["secrets"] == {"SETUP": "MOSEKLM_LICENSE"}


def test_without_a_mapping_the_lock_has_no_secrets(make_repo: Any) -> None:
    _, proj = _first_synced(make_repo, {CALLER: _CALLER_TEXT.format("SETUP")}, [".github"])
    assert proj.read(CALLER) == _CALLER_TEXT.format("SETUP")
    assert "secrets" not in load_yaml(proj.path / ".rhiza" / "template.lock")


def test_a_changed_mapping_applies_without_a_template_update(make_repo: Any) -> None:
    # Each step syncs the same template commit, and keeps a local edit made on the way.
    body = _CALLER_TEXT + "".join(f"# line {n}\n" for n in range(20))
    _, proj = _first_synced(make_repo, {CALLER: body.format("SETUP")}, [".github"])
    proj.write(CALLER, body.format("SETUP") + "# local\n")
    proj.commit("local edit")
    for lines, name in (
        (["secrets:", "  SETUP: FIRST"], "FIRST"),
        (["secrets:", "  SETUP: SECOND"], "SECOND"),
        ([], "SETUP"),
    ):
        _remap(proj, *lines)
        assert sync.sync(proj.path, "main") == sync.EXIT_OK
        assert proj.read(CALLER) == body.format(name) + "# local\n"
        lock = load_yaml(proj.path / ".rhiza" / "template.lock")
        assert lock.get("secrets") == ({"SETUP": name} if lines else None)
        proj.commit("sync")


def test_a_mapping_survives_a_template_update(make_repo: Any) -> None:
    tmpl = _template(make_repo, {CALLER: _CALLER_TEXT.format("SETUP")})
    lines = [*_include(".github"), "secrets:", "  SETUP: MOSEKLM_LICENSE"]
    proj = _project(make_repo, tmpl, lines)
    sync.sync(proj.path, "main")
    proj.commit("first sync")
    # The update touches the renamed line's neighbour, where an unrenamed base would conflict.
    tmpl.write(CALLER, _CALLER_TEXT.format("SETUP") + "      OTHER: ${{ secrets.OTHER }}\n")
    tmpl.commit("v2")
    assert sync.sync(proj.path, "main") == sync.EXIT_OK
    expected = _CALLER_TEXT.format("MOSEKLM_LICENSE") + "      OTHER: ${{ secrets.OTHER }}\n"
    assert proj.read(CALLER) == expected


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        ("  SETPU: MOSEKLM_LICENSE", "no synced workflow reads: SETPU"),
        ("  SETUP: MY-SECRET", "'MY-SECRET' is not a secret name"),
    ],
)
def test_a_bad_mapping_stops_the_sync_before_it_writes(
    make_repo: Any, capsys: pytest.CaptureFixture[str], entry: str, message: str
) -> None:
    tmpl = _template(make_repo, {CALLER: _CALLER_TEXT.format("SETUP")})
    proj = _project(make_repo, tmpl, [*_include(".github"), "secrets:", entry])
    assert sync.main([str(proj.path)]) == sync.EXIT_ERROR
    assert message in capsys.readouterr().err
    assert not proj.exists(CALLER)
    assert not proj.exists(".rhiza/template.lock")


# --- base snapshot fetch failure ----------------------------------------------

_MISSING_SHA = "deadbeef" * 5


def _edited_project_with_lost_base(make_repo: Any, *includes: str) -> Repo:
    """A synced project with a committed local edit, whose lock names a missing commit."""
    tmpl = _template(make_repo, {"f.txt": "l1\nl2\nl3\n", "new.txt": "upstream\n"})
    proj = _project(make_repo, tmpl, _include("f.txt", *includes))
    proj.write("f.txt", "l1\nl2\nLOCAL\n")
    proj.write(
        ".rhiza/template.lock",
        f'sha: {_MISSING_SHA}\nrepo: "{tmpl.path.as_posix()}"\n'
        "host: github\nref: main\nfiles:\n- f.txt\n",
    )
    proj.commit("local edit")
    return proj


def test_an_unfetchable_base_stops_the_sync_and_keeps_local_edits(
    make_repo: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    proj = _edited_project_with_lost_base(make_repo)
    lock = proj.read(".rhiza/template.lock")

    assert sync.main([str(proj.path)]) == sync.EXIT_ERROR

    assert proj.read("f.txt") == "l1\nl2\nLOCAL\n"
    assert proj.read(".rhiza/template.lock") == lock
    assert proj.git("status", "--porcelain").stdout.strip() == ""
    err = capsys.readouterr().err
    assert _MISSING_SHA[:12] in err
    assert "Nothing was written" in err


def test_an_unfetchable_base_stops_the_sync_before_adopting_files(make_repo: Any) -> None:
    """`--adopt-unmanaged` writes to the target, so the base has to be fetched first."""
    proj = _edited_project_with_lost_base(make_repo, "new.txt")
    proj.write("new.txt", "unmanaged\n")
    proj.commit("unmanaged file")

    assert sync.main([str(proj.path), "--adopt-unmanaged"]) == sync.EXIT_ERROR

    assert proj.read("new.txt") == "unmanaged\n"
    assert proj.git("status", "--porcelain").stdout.strip() == ""
