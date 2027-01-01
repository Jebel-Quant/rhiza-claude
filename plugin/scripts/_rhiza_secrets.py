"""Write a repo's own secret names into the synced workflows — `secrets:` in template.yml.

The template reads its secrets under fixed names, such as ``RHIZA_SETUP_CREDENTIALS``. A
repo can map one to a name of its own, and the sync then writes that name into every
workflow it delivers. Only names pass through here, never a secret's value.

The rename is applied to a snapshot rather than to the repo, so the three-way merge sees
it as the template's text. That needs one precaution: the *base* snapshot has to be
renamed with the mapping the previous sync used, which is why the lock records it.
Renaming both sides with the current mapping would hide a changed mapping from the merge.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _rhiza_common import SyncError  # noqa: E402
from _rhiza_yaml import load_yaml  # noqa: E402

_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_EXPRESSION = re.compile(r"\$\{\{.*?\}\}", re.DOTALL)
_WORKFLOW_SUFFIXES = frozenset({".yml", ".yaml"})


def _check_name(name: Any) -> str:
    """Return *name* if GitHub accepts it as a secret name, else raise ``ValueError``.

    The name is written into workflow files, so anything else could change what they do.

    >>> _check_name("MOSEKLM_LICENSE")
    'MOSEKLM_LICENSE'
    >>> _check_name("GITHUB_TOKEN")
    Traceback (most recent call last):
    ValueError: secrets: 'GITHUB_TOKEN' is reserved, GitHub keeps names starting with GITHUB_
    """
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise ValueError(
            f"secrets: {name!r} is not a secret name "
            "(letters, digits and underscores, not starting with a digit)"
        )
    if name.upper().startswith("GITHUB_"):
        raise ValueError(f"secrets: {name!r} is reserved, GitHub keeps names starting with GITHUB_")
    return name


def parse_secrets(value: Any) -> dict[str, str]:
    """Return the `secrets:` mapping, from the template's names to the repo's own.

    Raises:
        ValueError: If *value* is not a mapping of secret names to secret names.

    >>> parse_secrets({"RHIZA_SETUP_CREDENTIALS": "MOSEKLM_LICENSE"})
    {'RHIZA_SETUP_CREDENTIALS': 'MOSEKLM_LICENSE'}
    >>> parse_secrets(None)
    {}
    """
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(
            "secrets must map the template's secret names to yours, "
            f"got {type(value).__name__}; example: RHIZA_SETUP_CREDENTIALS: MY_SECRET"
        )
    return {_check_name(theirs): _check_name(ours) for theirs, ours in value.items()}


def recorded_secrets(lock_path: Path) -> dict[str, str]:
    """Return the mapping the previous sync used, or ``{}`` when the lock has none."""
    try:
        return parse_secrets(load_yaml(lock_path).get("secrets"))
    except (OSError, ValueError):
        return {}


def _declaration(text: str, name: str) -> re.Match[str] | None:
    """Return where a reusable workflow declares *name* as a secret its callers pass.

    A caller's ``NAME: ${{ ... }}`` has a value on the same line and doesn't count.
    """
    if "workflow_call:" not in text:
        return None
    return re.search(rf"^( +){name}:[ \t]*(?:#.*)?(\r?)$", text, re.MULTILINE)


def _declare(text: str, name: str, ours: str) -> str:
    """Declare the optional secret *ours* before *name*, unless *text* declares it already.

    actionlint rejects a reusable workflow that reads a secret it doesn't declare.
    """
    found = _declaration(text, name)
    if found is None or _declaration(text, ours):
        return text
    indent, cr = found.groups()
    added = f"{indent}{ours}:{cr}\n{indent}  required: false{cr}\n"
    return text[: found.start()] + added + text[found.start() :]


def rename_in_text(text: str, mapping: dict[str, str]) -> tuple[str, set[str]]:
    """Rename the secrets *text* reads; return the new text and the names it did read.

    Only the lookup changes. The key on the left is the name a reusable workflow declares:

    >>> rename_in_text("  TOKEN: ${{ secrets.TOKEN }}", {"TOKEN": "MINE"})
    ('  TOKEN: ${{ secrets.MINE }}', {'TOKEN'})

    A workflow that can also be called receives the secret under the template's name, and
    finds it under the repo's own name when it runs directly. So it declares and reads both:

    >>> called = "on:\\n  workflow_call:\\n    secrets:\\n      TOKEN:\\n"
    >>> print(rename_in_text(called + "x: ${{ secrets.TOKEN }}", {"TOKEN": "MINE"})[0])
    on:
      workflow_call:
        secrets:
          MINE:
            required: false
          TOKEN:
    x: ${{ (secrets.MINE || secrets.TOKEN) }}
    """
    if not mapping:
        return text, set()
    found: set[str] = set()
    declared = {name for name in mapping if _declaration(text, name)}
    lookup = re.compile(rf"(?<![\w.-])secrets\.({'|'.join(mapping)})(?![\w-])")

    def rename(match: re.Match[str]) -> str:
        name = match[1]
        found.add(name)
        ours = f"secrets.{mapping[name]}"
        return f"({ours} || {match[0]})" if name in declared else ours

    text = _EXPRESSION.sub(lambda match: lookup.sub(rename, match[0]), text)
    for name in sorted(found & declared):
        text = _declare(text, name, mapping[name])
    return text, found


def rename_secrets(snapshot: Path, files: list[Path], mapping: dict[str, str]) -> set[str]:
    """Apply *mapping* to the workflows among *files*; return the names none of them reads."""
    unused = set(mapping)
    if not mapping:
        return unused
    for rel in files:
        if rel.parent != Path(".github/workflows") or rel.suffix not in _WORKFLOW_SUFFIXES:
            continue
        path = snapshot / rel
        # Bytes, so that line endings come out as the template has them on every platform.
        text, found = rename_in_text(path.read_bytes().decode("utf-8"), mapping)
        if found:
            path.write_bytes(text.encode("utf-8"))
        unused -= found
    return unused


def require_used(unused: set[str]) -> None:
    """Raise :class:`SyncError` if a mapped name is read by no synced workflow.

    Most likely it is misspelt, and ignoring it would leave the secret silently empty.
    """
    if unused:
        raise SyncError(
            f"template.yml renames secrets that no synced workflow reads: "
            f"{', '.join(sorted(unused))}. Check the spelling, or remove the entry if its "
            "workflow is excluded."
        )
