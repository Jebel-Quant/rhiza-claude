"""Tests for the per-bundle change list (`scripts/bundle_changes.py`, #303).

Each test builds a throwaway template repository with one commit per kind of change and two
tags, plus a consumer whose `template.yml` points at it by path, so the acceptance criteria
of Jebel-Quant/rhiza#1850 are checked against commits whose effect is known:

- given two refs and the consumer's selection, exactly the relevant commits come back;
- the body for a consumer selecting N bundles names no other bundle.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import bundle_changes as bc
import pytest
from _rhiza_common import SyncError
from _rhiza_template import Template

_BUNDLES = """\
bundles:
  core: {}
  rust-core:
    requires: [core]
  github:
    requires: [core]
  github-tests:
    requires: [core, github]
  gitlab:
    requires: [core]
  remapped:
    files:
      - source: extras/tool.cfg
        dest: tool.cfg
profiles:
  rust-local:
    bundles: [core, rust-core]
"""

_STUB = "jobs:\n  ci:\n    uses: jebel-quant/rhiza/.github/workflows/rhiza_ci.yml@{tag}\n"
_FOREIGN = "jobs:\n  x:\n    uses: someone/else/.github/workflows/theirs.yml@v1\n"


def _git(repo: Path, *args: str) -> None:
    """Run git in *repo*, failing the test on error."""
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)  # noqa: S603, S607


def _commit(repo: Path, message: str, files: dict[str, str]) -> None:
    """Write *files* and commit them as *message*."""
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "--no-verify", "-q", "-m", message)


@pytest.fixture
def template_repo(tmp_path: Path, hermetic_git: None) -> Path:
    """A rhiza-shaped template with tags v1 and v2 and one commit per kind of change."""
    repo = tmp_path / "template"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _commit(
        repo,
        "initial",
        {
            ".rhiza/template-bundles.yml": _BUNDLES,
            "bundles/core/Makefile": "a\n",
            "bundles/rust-core/deny.toml": "a\n",
            "bundles/github/.github/CONFIG.md": "a\n",
            "bundles/github-tests/.github/workflows/rhiza_ci.yml": _STUB.format(tag="v1"),
            "bundles/github-tests/.github/workflows/foreign.yml": _FOREIGN,
            "bundles/gitlab/.gitlab-ci.yml": "a\n",
            "extras/tool.cfg": "a\n",
            ".github/workflows/rhiza_ci.yml": "a\n",
            "utils/tool.py": "a\n",
        },
    )
    _git(repo, "tag", "v1")
    _commit(repo, "fix(core): shim (#12) thanks @bot", {"bundles/core/Makefile": "b\n"})
    _commit(repo, "fix(rust-core): deny", {"bundles/rust-core/deny.toml": "b\n"})
    _commit(repo, "fix(ci): reusable workflow", {".github/workflows/rhiza_ci.yml": "b\n"})
    _commit(repo, "fix(gitlab): pipeline", {"bundles/gitlab/.gitlab-ci.yml": "b\n"})
    _commit(repo, "fix: remapped source", {"extras/tool.cfg": "b\n"})
    _commit(repo, "chore: mother repo only", {"utils/tool.py": "b\n"})
    _commit(
        repo,
        "chore: release v2",
        {"bundles/github-tests/.github/workflows/rhiza_ci.yml": _STUB.format(tag="v2")},
    )
    _git(repo, "tag", "v2")
    return repo


def _consumer(tmp_path: Path, template_repo: Path, selection: str) -> Path:
    """A consumer whose `template.yml` follows *template_repo* with *selection*."""
    consumer = tmp_path / "consumer"
    (consumer / ".rhiza").mkdir(parents=True)
    (consumer / ".rhiza" / "template.yml").write_text(
        f'repository: "{template_repo.as_posix()}"\nref: v1\n{selection}', encoding="utf-8"
    )
    return consumer


def _run(tmp_path: Path, template_repo: Path, selection: str, *extra: str) -> int:
    """Run `main` for a consumer with *selection*, from v1 to v2 unless *extra* overrides."""
    consumer = _consumer(tmp_path, template_repo, selection)
    return bc.main([str(consumer), "--from", "v1", "--to", "v2", *extra])


def _subjects(tmp_path: Path, template_repo: Path, selection: str, capsys) -> dict[str, list[str]]:
    """Return each bundle's commit subjects, from the --json output."""
    assert _run(tmp_path, template_repo, selection, "--json") == bc.EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    return {b["bundle"]: [c["subject"] for c in b["commits"]] for b in payload["bundles"]}


# --- Exactly the commits that reach the selection, and nothing else.


def test_a_rust_local_consumer_sees_only_its_bundles(tmp_path, template_repo, capsys):
    """No GitHub, no GitLab, no template-only commits, no release commit."""
    assert _subjects(tmp_path, template_repo, "profiles: [rust-local]\n", capsys) == {
        "core": ["fix(core): shim (#12) thanks @bot"],
        "rust-core": ["fix(rust-core): deny"],
    }


def test_a_reusable_workflow_change_reaches_the_stub_bundle(tmp_path, template_repo, capsys):
    """github-tests' folder changed only in the release; the workflow its stub calls changed."""
    subjects = _subjects(tmp_path, template_repo, "templates: [github-tests]\n", capsys)
    assert subjects == {
        "core": ["fix(core): shim (#12) thanks @bot"],
        "github-tests": ["fix(ci): reusable workflow"],
    }


def test_a_stub_calling_another_repository_adds_nothing(template_repo):
    """`someone/else/...theirs.yml` is not a file of this template."""
    paths = bc._delivered_paths(template_repo, ("v1", "v2"), ["bundles/github-tests/"])
    assert paths == [".github/workflows/rhiza_ci.yml", "bundles/github-tests/"]


def test_a_bundle_with_files_counts_its_sources(tmp_path, template_repo, capsys):
    """A `files:` bundle is delivered from its sources, not from `bundles/<name>/`."""
    assert _subjects(tmp_path, template_repo, "templates: [remapped]\n", capsys) == {
        "remapped": ["fix: remapped source"]
    }


def test_a_branch_ref_resolves_through_origin(tmp_path, template_repo, capsys):
    """`template-branch: dev` exists in a clone only as `origin/dev`."""
    _git(template_repo, "branch", "dev", "v1")
    consumer = _consumer(tmp_path, template_repo, "profiles: [rust-local]\n")
    assert bc.main([str(consumer), "--from", "dev", "--to", "v2"]) == bc.EXIT_OK
    assert "fix(core): shim" in capsys.readouterr().out


def test_between_a_tag_and_itself_there_is_nothing(template_repo):
    """And the renderer says so rather than printing an empty section."""
    template = Template(repository=str(template_repo), ref="v2", profiles=["rust-local"])
    assert bc.changes(template_repo, template, "v2", "v2") == []


# --- The markdown body names only the bundles the consumer selected.


def test_the_body_mentions_no_other_bundle(tmp_path, template_repo, capsys):
    """rhiza#1850's acceptance: a consumer selecting N bundles reads about those N."""
    assert _run(tmp_path, template_repo, "profiles: [rust-local]\n") == bc.EXIT_OK
    body = capsys.readouterr().out
    headings = [
        line.removeprefix("#### ") for line in body.splitlines() if line.startswith("#### ")
    ]
    assert headings == ["core", "rust-core"]
    for other in ("github", "gitlab", "remapped"):
        assert other not in body


# --- A failure is loud and distinct; never an empty, reassuring list.


def test_an_unknown_profile_exits_1(tmp_path, template_repo, capsys):
    """The sync's own error, naming the profiles that exist."""
    assert _run(tmp_path, template_repo, "profiles: [nope]\n") == bc.EXIT_SELECTION
    assert "Profile 'nope' was not found" in capsys.readouterr().err


def test_an_unknown_bundle_exits_1(tmp_path, template_repo, capsys):
    """A `templates:` typo is not silently dropped."""
    assert _run(tmp_path, template_repo, "templates: [nope]\n") == bc.EXIT_SELECTION
    assert "'nope' does not exist" in capsys.readouterr().err


def test_an_unknown_ref_exits_2(tmp_path, template_repo, capsys):
    """Git's own complaint, not a traceback and not a misreported selection."""
    consumer = _consumer(tmp_path, template_repo, "profiles: [rust-local]\n")
    assert bc.main([str(consumer), "--from", "v1", "--to", "v9"]) == bc.EXIT_GIT
    assert "git failed" in capsys.readouterr().err


def test_no_template_yml_exits_1(tmp_path, capsys):
    """Not a rhiza-managed repo."""
    assert bc.main([str(tmp_path), "--from", "v1", "--to", "v2"]) == bc.EXIT_SELECTION
    assert "No template.yml" in capsys.readouterr().err


def test_a_ref_without_the_bundles_file(template_repo):
    """The config is read at the new ref; a ref that lacks it is a selection error."""
    _git(template_repo, "checkout", "-q", "--orphan", "bare")
    _git(template_repo, "rm", "-rqf", ".")
    _commit(template_repo, "empty", {"README.md": "x\n"})
    with pytest.raises(SyncError, match="does not exist at bare"):
        bc._bundles_at(template_repo, "bare", ".rhiza/template-bundles.yml")


def test_a_bundles_file_that_does_not_parse(template_repo):
    """A damaged config is reported as such, not as a crash."""
    _commit(template_repo, "break", {".rhiza/template-bundles.yml": "- just\n- a list\n"})
    with pytest.raises(SyncError, match="does not parse"):
        bc._bundles_at(template_repo, "HEAD", ".rhiza/template-bundles.yml")


def test_parse_log_drops_release_commits_and_blank_lines():
    """Release commits describe no bundle; a line without a subject is not a commit."""
    assert bc.parse_log("aaa\tchore: release v2.0.0\n\nbbb\tfix: x\n") == [
        bc.Commit("bbb", "fix: x")
    ]


def test_nothing_to_report_says_so():
    """An empty section would read like a rendering bug, or like nothing changed."""
    assert bc.to_markdown([], "v1", "v2", "o/r").endswith("No changes to the selected bundles.")


# --- Subjects pasted into another repo's PR link and notify nothing there (#308).


def test_the_body_qualifies_issue_refs_and_disarms_mentions(tmp_path, template_repo, capsys):
    """`#12` is the template's issue; in the consumer's PR it must say whose."""
    assert _run(tmp_path, template_repo, "profiles: [rust-local]\n") == bc.EXIT_OK
    body = capsys.readouterr().out
    slug = bc.repo_slug(template_repo.as_posix())
    assert f"fix(core): shim ({slug}#12) thanks `@bot`" in body
    assert " (#12)" not in body


@pytest.mark.parametrize(
    ("repository", "slug"),
    [
        ("jebel-quant/rhiza", "jebel-quant/rhiza"),
        ("https://github.com/jebel-quant/rhiza.git", "jebel-quant/rhiza"),
        ("https://gitlab.com/group/sub/project/", "group/sub/project"),
        ("git@github.com:jebel-quant/rhiza.git", "jebel-quant/rhiza"),
    ],
)
def test_the_slug_is_the_path_a_forge_resolves(repository, slug):
    """Shorthand, HTTPS and SSH spellings of one template qualify a reference the same way."""
    assert bc.repo_slug(repository) == slug


def test_json_keeps_subjects_as_git_has_them(tmp_path, template_repo, capsys):
    """Only the markdown is rewritten; a machine reader gets the raw subject."""
    subjects = _subjects(tmp_path, template_repo, "profiles: [rust-local]\n", capsys)
    assert "fix(core): shim (#12) thanks @bot" in subjects["core"]


# --- --base starts the range where the last sync really was (#308).


def _synced_consumer(tmp_path: Path, template_repo: Path, config: str, lock: str | None) -> Path:
    """A consumer git repo whose committed `template.yml` (and lock, if any) are given."""
    consumer = tmp_path / "consumer"
    files = {".rhiza/template.yml": f'repository: "{template_repo.as_posix()}"\n{config}'}
    if lock is not None:
        files[".rhiza/template.lock"] = lock
    consumer.mkdir()
    _git(consumer, "init", "-q", "-b", "main")
    _commit(consumer, "synced", files)
    return consumer


def _sha(repo: Path, rev: str) -> str:
    """The full commit id *rev* names in *repo*."""
    return subprocess.run(  # noqa: S603, S607
        ["git", "rev-parse", rev], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def test_a_branch_tracking_repo_starts_at_its_locked_sha(tmp_path, template_repo, capsys):
    """`template-branch: main` names where it is going, not where it was synced."""
    # Synced once main had the core fix (v1's first child), before anything else.
    after_core = _sha(template_repo, "main~6")
    consumer = _synced_consumer(
        tmp_path,
        template_repo,
        "template-branch: main\nprofiles: [rust-local]\n",
        f"sha: {after_core}\nref: main\n",
    )
    assert bc.main([str(consumer), "--base", "HEAD", "--to", "main", "--json"]) == bc.EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload["from"] == after_core
    # The core fix is the locked commit itself; only rust-core's comes after it.
    assert {b["bundle"]: len(b["commits"]) for b in payload["bundles"]} == {"rust-core": 1}


def test_the_heading_names_the_locked_ref_and_sha(tmp_path, template_repo, capsys):
    """A reader sees which release, and exactly which commit, the list starts from."""
    sha = _sha(template_repo, "v1")
    consumer = _synced_consumer(
        tmp_path, template_repo, "ref: v2\nprofiles: [rust-local]\n", f"sha: {sha}\nref: v1\n"
    )
    assert bc.main([str(consumer), "--base", "HEAD", "--to", "v2"]) == bc.EXIT_OK
    assert f"### Template changes v1 ({sha[:7]}) → v2" in capsys.readouterr().out


def test_a_lock_without_a_ref_is_named_by_its_sha(tmp_path, template_repo):
    """An older lock may carry only the sha."""
    sha = _sha(template_repo, "v1")
    consumer = _synced_consumer(tmp_path, template_repo, "ref: v1\n", f"sha: {sha}\n")
    assert bc.synced_from(consumer, "HEAD") == (sha, sha[:7])


def test_with_no_lock_it_starts_at_the_committed_ref(tmp_path, template_repo):
    """A repo never synced has no lock; template.yml's ref at the base is the best start."""
    consumer = _synced_consumer(tmp_path, template_repo, "ref: v1\n", None)
    assert bc.synced_from(consumer, "HEAD") == ("v1", "v1")


def test_a_base_saying_nothing_is_a_selection_error(tmp_path, template_repo, capsys):
    """No sha and no ref: refuse rather than guess a start."""
    consumer = _synced_consumer(tmp_path, template_repo, "profiles: [rust-local]\n", None)
    assert bc.main([str(consumer), "--base", "HEAD", "--to", "v2"]) == bc.EXIT_SELECTION
    assert "names a synced ref" in capsys.readouterr().err


def test_an_unknown_base_exits_2(tmp_path, template_repo, capsys):
    """A base revision the consumer lacks is git's failure, not a selection one."""
    consumer = _synced_consumer(tmp_path, template_repo, "ref: v1\nprofiles: [rust-local]\n", None)
    assert bc.main([str(consumer), "--base", "nope", "--to", "v2"]) == bc.EXIT_GIT
    assert "git failed" in capsys.readouterr().err


def test_a_lock_that_does_not_parse(tmp_path, template_repo):
    """A damaged lock at the base is reported as such."""
    consumer = _synced_consumer(tmp_path, template_repo, "ref: v1\n", "- just\n- a list\n")
    with pytest.raises(SyncError, match="template.lock at HEAD does not parse"):
        bc.synced_from(consumer, "HEAD")


def test_base_and_from_are_exclusive(tmp_path):
    """One start, stated once."""
    with pytest.raises(SystemExit):
        bc.main([str(tmp_path), "--base", "HEAD", "--from", "v1", "--to", "v2"])


# --- A blob that cannot be fetched is a git failure, never "file missing" (#310).


def _unreachable_clone(template_repo: Path, dest: Path) -> Path:
    """A blobless clone of *template_repo* whose promisor remote has gone away.

    Trees and history are local, so absence can still be decided; every blob fetch fails,
    which is what a dropped network does to the real clone mid-run.
    """
    _git(template_repo, "config", "uploadpack.allowFilter", "true")
    subprocess.run(  # noqa: S603, S607
        [
            "git",
            "clone",
            "-q",
            "--filter=blob:none",
            "--no-checkout",
            template_repo.as_uri(),
            str(dest),
        ],
        check=True,
        capture_output=True,
    )
    _git(dest, "remote", "set-url", "origin", (dest.parent / "gone").as_uri())
    return dest


def test_an_unfetchable_file_raises_rather_than_reading_as_absent(tmp_path, template_repo):
    """The file is in the tree; only its content is out of reach."""
    clone = _unreachable_clone(template_repo, tmp_path / "clone")
    with pytest.raises(bc.GitFailed):
        bc._show(clone, "v2", "bundles/core/Makefile")


def test_absence_is_decided_without_the_network(tmp_path, template_repo):
    """A path the tree lacks is still `None` with the remote gone: no fetch was needed."""
    clone = _unreachable_clone(template_repo, tmp_path / "clone")
    assert bc._show(clone, "v2", "bundles/core/nope.txt") is None


def test_an_unfetchable_stub_is_not_silently_dropped(tmp_path, template_repo):
    """Before #310 its workflow calls vanished and the list came out short, exit 0."""
    clone = _unreachable_clone(template_repo, tmp_path / "clone")
    with pytest.raises(bc.GitFailed):
        bc._delivered_paths(clone, ("v1", "v2"), ["bundles/github-tests/"])


def test_an_unfetchable_bundles_file_exits_2_not_1(tmp_path, template_repo, capsys, monkeypatch):
    """A fetch failure is git's, not a missing `template-bundles.yml` (a selection error)."""

    def broken_clone(template: Template, dest: Path) -> None:
        _unreachable_clone(template_repo, dest)

    monkeypatch.setattr(bc, "_clone", broken_clone)
    assert _run(tmp_path, template_repo, "templates: [github-tests]\n") == bc.EXIT_GIT
    err = capsys.readouterr().err
    assert "git failed" in err
    assert "does not exist" not in err


class TestCommit:
    def test_is_a_value(self):
        assert bc.Commit("abc1234", "fix: x") == bc.Commit("abc1234", "fix: x")


class TestBundleChanges:
    def test_starts_empty(self):
        entry = bc.BundleChanges("core")
        assert (entry.paths, entry.commits) == ([], [])


class TestGitFailed:
    def test_carries_gits_complaint(self, template_repo):
        with pytest.raises(bc.GitFailed, match="unknown revision|bad revision|Needed a single"):
            bc._git(template_repo, ["rev-parse", "--verify", "v9^{commit}"])
