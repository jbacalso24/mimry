from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from mimry import mcp_tools

ROOT = Path(__file__).resolve().parents[1]
CANARY = "tomatocanary42"

ONE = """def helper(x):
    return leaf(x)


def leaf(x):
    return x


def main():
    return helper(1)
"""

TWIN = """def leaf():
    return 2
"""

SECRET = f"""password = "{CANARY}"


def keyed():
    return 1
"""

GUIDE = """# Guide

## Install

Run it.

## Usage

Use it.
"""


def _long_file() -> str:
    body = "".join(f"    value_{i} = {i}\n" for i in range(199))
    return "def long_one():\n" + body


# A form feed is a line break to str.splitlines, not to the index.
FORM_FEED = "import os\n\x0c\n\ndef after_feed():\n    return os\n"


def _wide_file() -> str:
    body = "".join(f"    text_{i} = '{'a' * 94}'\n" for i in range(99))
    return "def wide_one():\n" + body


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def _mimry(cwd: Path, cache: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src")
    env["MIMRY_CACHE_HOME"] = str(cache)
    return subprocess.run(
        [sys.executable, "-m", "mimry.cli", *args],
        cwd=cwd,
        env=env,
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=False,
    )


@pytest.fixture(scope="module")
def repo(tmp_path_factory) -> Path:
    base = tmp_path_factory.mktemp("symbol_source")
    cache = base / "cache"
    repo = base / "repo"
    (repo / "app").mkdir(parents=True)
    (repo / "docs").mkdir()
    (repo / "app" / "one.py").write_text(ONE, encoding="utf-8")
    (repo / "app" / "twin.py").write_text(TWIN, encoding="utf-8")
    (repo / "app" / "secret.py").write_text(SECRET, encoding="utf-8")
    (repo / "app" / "long.py").write_text(_long_file(), encoding="utf-8")
    (repo / "app" / "wide.py").write_text(_wide_file(), encoding="utf-8")
    (repo / "app" / "feed.py").write_text(FORM_FEED, encoding="utf-8")
    (repo / "docs" / "guide.md").write_text(GUIDE, encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "MIMRY Test")
    _git(repo, "config", "user.email", "test@example.com")
    assert _mimry(repo, cache, "init").returncode == 0
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "Initial commit")
    assert _mimry(repo, cache, "index").returncode == 0
    return repo


@pytest.fixture(scope="module")
def cache(repo: Path) -> Path:
    return repo.parent / "cache"


def test_source_shows_code_and_callers(repo, cache):
    res = _mimry(repo, cache, "symbol", "helper", "--source")

    assert res.returncode == 0, res.stderr
    assert "function helper (app/one.py:1-2)" in res.stdout
    assert "    1  def helper(x):" in res.stdout
    assert "    2      return leaf(x)" in res.stdout
    assert "1 caller of helper (app/one.py:1)" in res.stdout
    assert "main" in res.stdout and "line 9" in res.stdout


def test_shared_name_lists_matches_and_prints_no_code(repo, cache):
    res = _mimry(repo, cache, "symbol", "leaf", "--source")
    callers = _mimry(repo, cache, "callers", "leaf")

    assert res.returncode == callers.returncode == 0, res.stderr
    assert 'Several symbols are named "leaf"; add --file <path>' in res.stdout
    assert "app/one.py:5" in res.stdout and "app/twin.py:1" in res.stdout
    assert "def leaf" not in res.stdout and "return x" not in res.stdout


def test_file_picks_one_symbol_with_its_path_or_path_line(repo, cache):
    by_file = _mimry(repo, cache, "symbol", "leaf", "--source", "--file", "app/twin.py")
    by_line = _mimry(repo, cache, "symbol", "leaf", "--source", "--file", "app/one.py:5")

    assert by_file.returncode == 0, by_file.stderr
    assert "function leaf (app/twin.py:1-2)" in by_file.stdout
    assert "return 2" in by_file.stdout and "return x" not in by_file.stdout
    assert "function leaf (app/one.py:5-6)" in by_line.stdout
    assert "return x" in by_line.stdout


def test_file_and_line_without_source_is_a_usage_error(repo, cache):
    res = _mimry(repo, cache, "symbol", "helper", "--file", "app/one.py")

    assert res.returncode == 2
    assert "--source" in res.stderr
    assert "function helper" not in res.stdout


def test_secret_file_gives_no_code_but_keeps_location_and_callers(repo, cache):
    res = _mimry(repo, cache, "symbol", "keyed", "--source")

    assert res.returncode == 0, res.stderr
    assert "function keyed (app/secret.py:4-5)" in res.stdout
    assert "may hold a secret" in res.stdout
    assert CANARY not in res.stdout and CANARY not in res.stderr


def test_long_symbol_is_cut_and_names_the_lines_left_out(repo, cache):
    res = _mimry(repo, cache, "symbol", "long_one", "--source")

    assert res.returncode == 0, res.stderr
    assert "value_148" in res.stdout
    assert "value_149" not in res.stdout
    assert "Lines 151-200 are left out" in res.stdout


def test_form_feed_does_not_shift_the_lines(repo, cache):
    res = _mimry(repo, cache, "symbol", "after_feed", "--source")

    assert "    4  def after_feed():" in res.stdout, res.stdout
    assert "    5      return os" in res.stdout


def test_markdown_heading_shows_its_section_and_no_callers(repo, cache):
    res = _mimry(repo, cache, "symbol", "Install", "--source")

    assert res.returncode == 0, res.stderr
    assert "heading Install (docs/guide.md:3-6)" in res.stdout
    assert "## Install" in res.stdout and "Run it." in res.stdout
    assert "caller" not in res.stdout.lower()


def test_no_exact_match_prints_the_same_as_symbol_alone(repo, cache):
    plain = _mimry(repo, cache, "symbol", "helpe")
    source = _mimry(repo, cache, "symbol", "helpe", "--source")

    assert source.returncode == plain.returncode == 0
    assert source.stdout == plain.stdout


def test_mcp_source_carries_code_and_callers(repo, cache, monkeypatch):
    monkeypatch.setenv("MIMRY_CACHE_HOME", str(cache))

    payload = mcp_tools.mimry_symbol("helper", str(repo), source=True)

    assert payload["source"]["path"] == "app/one.py"
    assert payload["source"]["start_line"] == 1
    assert payload["source"]["end_line"] == 2
    assert payload["source"]["text"] == "def helper(x):\n    return leaf(x)"
    assert payload["source"]["truncated"] is False
    assert {r["name"] for r in payload["callers"]["results"]} == {"main"}


def test_mcp_source_with_relations_is_an_error(repo, cache, monkeypatch):
    monkeypatch.setenv("MIMRY_CACHE_HOME", str(cache))

    payload = mcp_tools.mimry_symbol("helper", str(repo), relations="callers", source=True)

    assert payload["returncode"] == 2
    assert "source" in payload["error"]["message"]


def test_mcp_withheld_secret_has_a_status_and_no_text(repo, cache, monkeypatch):
    monkeypatch.setenv("MIMRY_CACHE_HOME", str(cache))

    payload = mcp_tools.mimry_symbol("keyed", str(repo), source=True)

    assert payload["source"]["status"] == "sensitive"
    assert payload["source"]["path"] == "app/secret.py"
    assert "text" not in payload["source"]
    assert CANARY not in json.dumps(payload)


def test_mcp_long_symbol_is_cut_at_150_lines_and_8000_chars(repo, cache, monkeypatch):
    monkeypatch.setenv("MIMRY_CACHE_HOME", str(cache))

    long_payload = mcp_tools.mimry_symbol("long_one", str(repo), source=True)
    wide_payload = mcp_tools.mimry_symbol("wide_one", str(repo), source=True)

    assert long_payload["source"]["truncated"] is True
    assert long_payload["source"]["end_line"] == 200
    assert long_payload["source"]["left_out"] == "151-200"
    assert len(long_payload["source"]["text"].splitlines()) == 150
    assert wide_payload["source"]["truncated"] is True
    assert len(wide_payload["source"]["text"]) <= 8000


def test_symbol_file_typed_in_another_case_is_found(repo, cache):
    res = _mimry(repo, cache, "symbol", "helper", "--source", "--file", "APP/ONE.PY:1")

    assert res.returncode == 0, res.stderr
    assert "def helper(x):" in res.stdout


def test_symbol_source_picks_a_dotted_method(tmp_path):
    cache = tmp_path / "cache"
    repo = tmp_path / "repo"
    (repo / "app").mkdir(parents=True)
    (repo / "app" / "store.py").write_text(
        "class Store:\n    def save(self, o):\n        return o\n", encoding="utf-8"
    )
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "MIMRY Test")
    _git(repo, "config", "user.email", "test@example.com")
    assert _mimry(repo, cache, "init").returncode == 0
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "Initial commit")
    assert _mimry(repo, cache, "index").returncode == 0

    res = _mimry(repo, cache, "symbol", "Store.save", "--source")

    assert res.returncode == 0, res.stderr
    assert "method Store.save (app/store.py:2-3)" in res.stdout
