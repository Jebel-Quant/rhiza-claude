"""Tests for the pytest-floor CLI (`scripts/set_pytest_floor.py`)."""

from __future__ import annotations

import json

import set_pytest_floor as spf

_LOW = '[dependency-groups]\ntest = ["pytest>=8.0"]\n'


def test_raises_the_bound_on_disk_then_settles(tmp_path):
    manifest = tmp_path / "pyproject.toml"
    manifest.write_text(_LOW, encoding="utf-8")
    assert spf.set_pytest_floor(tmp_path)["modified"] == ["pyproject.toml"]
    assert "pytest>=9.0" in manifest.read_text(encoding="utf-8")
    again = spf.set_pytest_floor(tmp_path)
    assert again == {"modified": [], "notes": ["no pytest bound below the floor"]}


def test_a_ceiling_is_reported_and_left(tmp_path):
    manifest = tmp_path / "pyproject.toml"
    text = _LOW.replace(">=8.0", "<9")
    manifest.write_text(text, encoding="utf-8")
    summary = spf.set_pytest_floor(tmp_path)
    assert summary["modified"] == []
    assert "'pytest<9'" in summary["notes"][0]
    assert manifest.read_text(encoding="utf-8") == text


def test_a_repo_without_a_pyproject_is_a_no_op(tmp_path, capsys):
    assert spf.main([str(tmp_path)]) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "absent" in captured.err


def test_main_prints_what_it_modified(tmp_path, capsys):
    (tmp_path / "pyproject.toml").write_text(_LOW, encoding="utf-8")
    assert spf.main([str(tmp_path)]) == 0
    assert capsys.readouterr().out == "modified pyproject.toml\n"


def test_main_json(tmp_path, capsys):
    (tmp_path / "pyproject.toml").write_text(_LOW, encoding="utf-8")
    assert spf.main([str(tmp_path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["modified"] == ["pyproject.toml"]


def test_a_crlf_manifest_changes_only_the_bound(tmp_path):
    manifest = tmp_path / "pyproject.toml"
    before = b'[project]\r\nname = "demo"\r\n\r\n[dependency-groups]\r\ntest = ["pytest>=8.0"]\r\n'
    manifest.write_bytes(before)
    spf.set_pytest_floor(tmp_path)
    assert manifest.read_bytes() == before.replace(b">=8.0", b">=9.0")
