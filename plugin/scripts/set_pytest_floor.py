#!/usr/bin/env python3
"""Raise a repo's pytest requirement to the plugin's floor — run by `/rhiza:update`.

Edits ``pyproject.toml``'s ``[dependency-groups]`` and nothing else; the rules are
`_rhiza_pytest`'s. A repo with no ``pyproject.toml`` (Rust, Go) is a no-op, so the caller
need not know the language. The lockfile is the caller's: this is stdlib-only and offline.

Usage:
  uv run --python 3.12 --no-project python scripts/set_pytest_floor.py [TARGET] [--json]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _rhiza_common import rewrite_text  # noqa: E402
from _rhiza_pytest import PYTEST_FLOOR, held_note, raise_pytest_floor  # noqa: E402

_PYPROJECT = "pyproject.toml"


def set_pytest_floor(target: Path) -> dict[str, list[str]]:
    """Raise the pytest floor of the repo at *target*; return a summary dict."""
    manifest = target / _PYPROJECT
    if not manifest.is_file():
        return {"modified": [], "notes": [f"{_PYPROJECT} absent — no pytest floor to raise"]}

    text, raised, held = raise_pytest_floor(manifest.read_text(encoding="utf-8"))
    notes = [f"{_PYPROJECT}: {old!r} raised to >={PYTEST_FLOOR}" for old in raised]
    notes += [held_note(requirement) for requirement in held]
    if raised:
        rewrite_text(manifest, text)
    return {
        "modified": [_PYPROJECT] if raised else [],
        "notes": notes or ["no pytest bound below the floor"],
    }


def main(argv: list[str] | None = None) -> int:
    """Entry point: parse args, raise the floor, return an exit code."""
    parser = argparse.ArgumentParser(description=f"Raise pytest's lower bound to {PYTEST_FLOOR}.")
    parser.add_argument(
        "target", nargs="?", default=".", help="Repository root (default: current directory)."
    )
    parser.add_argument(
        "--json", dest="json_output", action="store_true", help="Emit the summary as JSON."
    )
    args = parser.parse_args(argv)
    summary = set_pytest_floor(Path(args.target).resolve())

    if args.json_output:
        print(json.dumps(summary, indent=2))
    else:
        for path in summary["modified"]:
            print(f"modified {path}")
        for note in summary["notes"]:
            print(f"note     {note}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
