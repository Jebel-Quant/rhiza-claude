#!/usr/bin/env python3
r"""List the template commits between two refs that reach this repo's bundles (#303).

A sync PR jumps between template releases, and the template's ``CHANGELOG.md`` describes
the whole template: a Rust project on ``rust-local`` has to read about ``github-book`` and
``gitlab-marimo`` to find the two lines that concern it. This answers the narrower question
for `/rhiza:update`'s PR body -- *which commits between the old ref and the new one changed
something this repo receives?* -- grouped by bundle, naming no other bundle
(Jebel-Quant/rhiza#1850).

The answer comes from paths, not commit scopes, so it holds whatever the commit messages
say. A bundle delivers

* its ``files:`` sources from ``template-bundles.yml``, or ``bundles/<name>/`` when it
  lists none -- exactly what a sync copies; and
* every reusable workflow its workflow stubs call. A stub running
  ``<owner>/<repo>/.github/workflows/rhiza_ci.yml@<tag>`` is affected by a change to that
  file in the template, with nothing under the bundle's own folder changing.

The selection is this repo's ``template.yml`` -- profiles expanded, ``requires`` followed --
resolved against ``template-bundles.yml`` at the *new* ref, as the sync resolves it.
Release commits (``chore: release vX``) rewrite every stub's tag and say nothing about any
bundle, so they are left out.

The template is cloned without blobs (``--filter=blob:none``): full history and trees, so
``git log -- <paths>`` works, and only the handful of files read here are fetched.

Usage:
  uv run --python 3.12 --no-project python \
      scripts/bundle_changes.py [TARGET] --from OLD --to NEW [--json]

Exit codes:
  0  the change list was printed (possibly "No changes to the selected bundles.")
  1  the selection cannot be resolved: no template.yml, or an unknown profile or bundle
  2  a git failure: the clone, or a ref the template does not have
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess  # nosec B404
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _rhiza_bundles import Bundles, resolve_bundle_names  # noqa: E402
from _rhiza_common import SyncError  # noqa: E402
from _rhiza_template import Template, load_template  # noqa: E402
from _rhiza_yaml import load_yaml  # noqa: E402

EXIT_OK = 0
EXIT_SELECTION = 1
EXIT_GIT = 2

# A stub's call into a reusable workflow of some repository: `uses: o/r/.github/workflows/x.yml@v1`.
_CALLS = re.compile(r"uses:\s*[\w.-]+/[\w.-]+/(\.github/workflows/[^@\s]+)@")
# A release commit touches every stub (their `@tag`) and describes none of them.
_RELEASE = re.compile(r"^chore: release v\d")


class GitFailed(Exception):
    """A git invocation exited non-zero, carrying the stderr to report."""


@dataclass(frozen=True)
class Commit:
    """One template commit that changed something a bundle delivers."""

    sha: str
    subject: str


@dataclass
class BundleChanges:
    """The commits that touched one bundle, and the template paths that made them count."""

    bundle: str
    paths: list[str] = field(default_factory=list)
    commits: list[Commit] = field(default_factory=list)


def _git(repo: Path, args: list[str]) -> str:
    """Run one read-only git command in *repo* and return its stdout.

    Raises:
        GitFailed: When git exits non-zero.
    """
    git = shutil.which("git") or "git"
    result = subprocess.run(  # nosec B603 - fixed git subcommands, no shell
        [git, *args], cwd=repo, capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        raise GitFailed(result.stderr.strip() or f"git {args[0]} failed")
    return result.stdout


def _show(repo: Path, ref: str, path: str) -> str | None:
    """Return *path*'s content at *ref*, or ``None`` when it does not exist there."""
    try:
        return _git(repo, ["show", f"{ref}:{path}"])
    except GitFailed:
        return None


def parse_log(text: str) -> list[Commit]:
    r"""Parse ``git log --format=%h%x09%s`` output, dropping release commits.

    >>> parse_log("abc1234\tfix(core): shim\nfff0000\tchore: release v1.2.0\n")
    [Commit(sha='abc1234', subject='fix(core): shim')]

    A subject may itself contain a tab; only the first one separates:

    >>> parse_log("abc1234\tfix: a\tb\n")[0].subject
    'fix: a\tb'
    """
    commits = []
    for line in text.splitlines():
        sha, _, subject = line.partition("\t")
        if subject and not _RELEASE.match(subject):
            commits.append(Commit(sha, subject))
    return commits


def to_markdown(entries: list[BundleChanges], old: str, new: str) -> str:
    """Render the change list for a sync PR body: one section per bundle, nothing else.

    >>> print(to_markdown([BundleChanges("core", [], [Commit("abc1234", "fix: x")])], "v1", "v2"))
    ### Template changes v1 → v2
    <BLANKLINE>
    #### core
    <BLANKLINE>
    - fix: x (abc1234)
    >>> print(to_markdown([], "v1", "v2"))
    ### Template changes v1 → v2
    <BLANKLINE>
    No changes to the selected bundles.
    """
    lines = [f"### Template changes {old} → {new}", ""]
    if not entries:
        lines.append("No changes to the selected bundles.")
    for entry in entries:
        lines += [f"#### {entry.bundle}", ""]
        lines += [f"- {c.subject} ({c.sha})" for c in entry.commits]
        lines.append("")
    return "\n".join(lines).rstrip("\n")


def _bundles_at(clone: Path, ref: str, bundles_path: str) -> Bundles:
    """Parse ``template-bundles.yml`` as the template had it at *ref*.

    Raises:
        SyncError: When the file is missing at *ref* or does not parse.
    """
    text = _show(clone, ref, bundles_path)
    if text is None:
        raise SyncError(f"{bundles_path} does not exist at {ref}")
    with tempfile.TemporaryDirectory() as tmp:
        config_file = Path(tmp) / "template-bundles.yml"
        config_file.write_text(text, encoding="utf-8")
        try:
            return Bundles.from_config(load_yaml(config_file))
        except ValueError as exc:
            raise SyncError(f"{bundles_path} at {ref} does not parse: {exc}") from exc


def _delivered_paths(clone: Path, refs: tuple[str, str], sources: list[str]) -> list[str]:
    """Return *sources* plus each reusable workflow a stub under them calls, at either ref.

    A called workflow counts only when the template itself has that file, so a stub calling
    some other repository's workflow adds nothing.
    """
    paths = set(sources)
    for ref in refs:
        listing = _git(clone, ["ls-tree", "-r", "--name-only", ref, "--", *sources]).splitlines()
        for path in listing:
            if "/.github/workflows/" in f"/{path}":
                for called in _CALLS.findall(_show(clone, ref, path) or ""):
                    if _git(clone, ["ls-tree", "--name-only", ref, "--", called]).strip():
                        paths.add(called)
    return sorted(paths)


def _commit(clone: Path, ref: str) -> str:
    """Return the commit *ref* names in *clone*: a tag, a SHA, or a branch.

    A clone has a local branch only for the template's default branch; any other branch
    a ``template-branch:`` names exists as ``origin/<name>``.

    Raises:
        GitFailed: When *ref* names no commit either way.
    """
    try:
        return _git(clone, ["rev-parse", "--verify", f"{ref}^{{commit}}"]).strip()
    except GitFailed:
        return _git(clone, ["rev-parse", "--verify", f"origin/{ref}^{{commit}}"]).strip()


def changes(clone: Path, template: Template, old: str, new: str) -> list[BundleChanges]:
    """Return, per delivered bundle, the commits in ``old..new`` that touched it.

    Raises:
        GitFailed: When either ref is not a commit in *clone*.
        SyncError: When the selection does not resolve at *new*.
    """
    old, new = _commit(clone, old), _commit(clone, new)
    bundles = _bundles_at(clone, new, template.bundles_path)
    result = []
    for name in bundles.closure(resolve_bundle_names(template, bundles)):
        sources = [source for source, _ in bundles.files[name]] or [f"bundles/{name}/"]
        paths = _delivered_paths(clone, (old, new), sources)
        log = _git(
            clone, ["log", "--no-merges", "--format=%h%x09%s", f"{old}..{new}", "--", *paths]
        )
        commits = parse_log(log)
        if commits:
            result.append(BundleChanges(name, paths, commits))
    return result


def _clone(template: Template, dest: Path) -> None:
    """Clone the template's full history into *dest* without blobs or a checkout."""
    _git(
        dest.parent,
        ["clone", "--quiet", "--filter=blob:none", "--no-checkout", template.git_url, str(dest)],
    )


def _payload(entries: list[BundleChanges], old: str, new: str) -> str:
    """Render *entries* as the ``--json`` document."""
    bundles = [
        {
            "bundle": e.bundle,
            "paths": e.paths,
            "commits": [{"sha": c.sha, "subject": c.subject} for c in e.commits],
        }
        for e in entries
    ]
    return json.dumps({"from": old, "to": new, "bundles": bundles}, indent=2)


def main(argv: list[str] | None = None) -> int:
    """Print the change list between two template refs for this repo's selection."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument(
        "target", nargs="?", default=".", help="the rhiza-managed repo (default: .)"
    )
    parser.add_argument(
        "--from", dest="old", required=True, help="the ref the repo is synced to, e.g. v1.14.0"
    )
    parser.add_argument("--to", dest="new", required=True, help="the ref it moves to, e.g. v1.15.0")
    parser.add_argument("--json", action="store_true", help="print JSON instead of markdown")
    args = parser.parse_args(argv)
    target = Path(args.target).resolve()
    work = Path(tempfile.mkdtemp())
    try:
        template = load_template(target, target / ".rhiza" / "template.yml")
        _clone(template, work / "template")
        entries = changes(work / "template", template, args.old, args.new)
    except SyncError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_SELECTION
    except GitFailed as exc:
        print(f"error: git failed: {exc}", file=sys.stderr)
        return EXIT_GIT
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print(
        _payload(entries, args.old, args.new)
        if args.json
        else to_markdown(entries, args.old, args.new)
    )
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
