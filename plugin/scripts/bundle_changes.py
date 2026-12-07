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

The range starts where the repo was last synced. ``--base REV`` reads that from
``.rhiza/template.lock`` *as committed at REV* -- its ``sha``, the commit the sync actually
materialised -- rather than from ``template.yml``'s ref, which for a ``template-branch:``
repo is a branch name that has long since moved (#308). It reads the lock at a revision,
not on disk, because by the time a PR body is written the sync has already rewritten the
lock to the new commit. With no lock at REV (a first sync) it falls back to the ref
``template.yml`` held there. ``--from`` names the start explicitly instead.

Subjects are written for the template's own tracker. In a consumer's PR a bare ``#1835``
would link to the *consumer's* issue 1835, and an ``@handle`` would notify that user, so
the markdown qualifies the one as ``owner/repo#1835`` and puts the other in backticks.
``--json`` keeps the subjects as git has them.

The template is cloned without blobs (``--filter=blob:none``): full history and trees, so
``git log -- <paths>`` works, and only the handful of files read here are fetched.

Usage:
  uv run --python 3.12 --no-project python \
      scripts/bundle_changes.py [TARGET] (--base REV | --from OLD) --to NEW [--json]

Exit codes:
  0  the change list was printed (possibly "No changes to the selected bundles.")
  1  the selection cannot be resolved: no template.yml, an unknown profile or bundle, or
     nothing at --base saying where the last sync started
  2  a git failure: the clone, a ref or revision that does not exist, or a file the
     template has that could not be fetched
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
from typing import Any
from urllib.parse import urlparse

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
# A bare issue/PR reference: `#12`, but not `o/r#12`, `&#12;` or `##12`.
_ISSUE_REF = re.compile(r"(?<![\w/#&])#(\d+)\b")
# A mention: `@name`, but not an e-mail address or one already in backticks.
_MENTION = re.compile(r"(?<![\w`])@([A-Za-z0-9][\w-]*)")

_LOCK = ".rhiza/template.lock"
_CONFIG = ".rhiza/template.yml"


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
    """Return *path*'s content at *ref*, or ``None`` when it does not exist there.

    Absence is decided from the tree, never from ``git show`` failing (#310). In a
    blobless clone ``git show`` fetches the blob on demand, so it also fails when the
    *network* does -- and reading that as "no such file" silently dropped a stub's
    workflows from the list (exit 0, short list) or misreported a fetch failure as a
    missing ``template-bundles.yml`` (exit 1). ``ls-tree`` reads only trees, which such
    a clone already holds, so the question "is it there?" needs no network at all.

    Raises:
        GitFailed: When *ref* is not a commit, or the content cannot be read.
    """
    if not _git(repo, ["ls-tree", "--name-only", ref, "--", path]).strip():
        return None
    return _git(repo, ["show", f"{ref}:{path}"])


def _yaml_at(repo: Path, rev: str, path: str) -> dict[str, Any] | None:
    """Parse *path* as *repo* had it at *rev*, or return ``None`` when it is absent there.

    Raises:
        GitFailed: When the file exists but cannot be read.
        SyncError: When the file exists but does not parse.
    """
    text = _show(repo, rev, path)
    if text is None:
        return None
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / Path(path).name
        copy.write_text(text, encoding="utf-8")
        try:
            return load_yaml(copy)
        except ValueError as exc:
            raise SyncError(f"{path} at {rev} does not parse: {exc}") from exc


def synced_from(target: Path, rev: str) -> tuple[str, str]:
    """Return the template commit *target* was last synced to, as recorded at *rev*.

    That is the lock's ``sha``, labelled with the lock's ``ref`` for the heading. With no
    lock at *rev* -- a repo never synced -- it is the ref ``template.yml`` held there.

    Returns:
        ``(start, label)``: what the range starts from, and how to name it to a reader.

    Raises:
        GitFailed: When *rev* is not a commit of *target*.
        SyncError: When neither file at *rev* says where to start.
    """
    _git(target, ["rev-parse", "--verify", f"{rev}^{{commit}}"])
    lock = _yaml_at(target, rev, _LOCK) or {}
    sha = str(lock.get("sha") or "")
    if sha:
        ref = str(lock.get("ref") or "")
        return sha, f"{ref} ({sha[:7]})" if ref else sha[:7]
    config = _yaml_at(target, rev, _CONFIG) or {}
    ref = str(config.get("ref") or config.get("template-branch") or "")
    if not ref:
        raise SyncError(f"neither {_LOCK} nor {_CONFIG} at {rev} names a synced ref")
    return ref, ref


def repo_slug(repository: str) -> str:
    """Return the ``owner/repo`` path a forge resolves a cross-repository reference against.

    >>> repo_slug("jebel-quant/rhiza")
    'jebel-quant/rhiza'
    >>> repo_slug("https://gitlab.com/group/sub/project.git")
    'group/sub/project'
    >>> repo_slug("git@github.com:jebel-quant/rhiza.git")
    'jebel-quant/rhiza'
    """
    if "://" in repository:
        repository = urlparse(repository).path
    elif repository.startswith("git@"):
        repository = repository.partition(":")[2]
    return repository.strip("/").removesuffix(".git")


def for_another_repo(subject: str, slug: str) -> str:
    """Rewrite *subject* so it links and notifies nothing in the repo it is pasted into.

    >>> for_another_repo("fix: shim (#12) thanks @bot, see a/b#3", "o/r")
    'fix: shim (o/r#12) thanks `@bot`, see a/b#3'
    >>> for_another_repo("mail me@example.com", "o/r")
    'mail me@example.com'
    """
    subject = _ISSUE_REF.sub(lambda m: f"{slug}#{m.group(1)}", subject)
    return _MENTION.sub(lambda m: f"`@{m.group(1)}`", subject)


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


def to_markdown(entries: list[BundleChanges], old: str, new: str, slug: str) -> str:
    """Render the change list for a sync PR body: one section per bundle, nothing else.

    Issue references in a subject are qualified with *slug*, the template's ``owner/repo``.

    >>> entry = BundleChanges("core", [], [Commit("abc1234", "fix: x (#7)")])
    >>> print(to_markdown([entry], "v1", "v2", "o/r"))
    ### Template changes v1 → v2
    <BLANKLINE>
    #### core
    <BLANKLINE>
    - fix: x (o/r#7) (abc1234)
    >>> print(to_markdown([], "v1", "v2", "o/r"))
    ### Template changes v1 → v2
    <BLANKLINE>
    No changes to the selected bundles.
    """
    lines = [f"### Template changes {old} → {new}", ""]
    if not entries:
        lines.append("No changes to the selected bundles.")
    for entry in entries:
        lines += [f"#### {entry.bundle}", ""]
        lines += [f"- {for_another_repo(c.subject, slug)} ({c.sha})" for c in entry.commits]
        lines.append("")
    return "\n".join(lines).rstrip("\n")


def _bundles_at(clone: Path, ref: str, bundles_path: str) -> Bundles:
    """Parse ``template-bundles.yml`` as the template had it at *ref*.

    Raises:
        SyncError: When the file is missing at *ref* or does not parse.
    """
    config = _yaml_at(clone, ref, bundles_path)
    if config is None:
        raise SyncError(f"{bundles_path} does not exist at {ref}")
    return Bundles.from_config(config)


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
    start = parser.add_mutually_exclusive_group(required=True)
    start.add_argument(
        "--base",
        metavar="REV",
        help="start where the lock committed at REV says the last sync was, e.g. origin/main",
    )
    start.add_argument("--from", dest="old", help="start at this template ref, e.g. v1.14.0")
    parser.add_argument("--to", dest="new", required=True, help="the ref it moves to, e.g. v1.15.0")
    parser.add_argument("--json", action="store_true", help="print JSON instead of markdown")
    args = parser.parse_args(argv)
    target = Path(args.target).resolve()
    work = Path(tempfile.mkdtemp())
    try:
        template = load_template(target, target / _CONFIG)
        old, label = synced_from(target, args.base) if args.base else (args.old, args.old)
        _clone(template, work / "template")
        entries = changes(work / "template", template, old, args.new)
    except SyncError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_SELECTION
    except GitFailed as exc:
        print(f"error: git failed: {exc}", file=sys.stderr)
        return EXIT_GIT
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print(
        _payload(entries, old, args.new)
        if args.json
        else to_markdown(entries, label, args.new, repo_slug(template.repository))
    )
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
