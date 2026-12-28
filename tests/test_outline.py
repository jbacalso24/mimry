from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from mimry import mcp_tools

ROOT = Path(__file__).resolve().parents[1]

ORDERS = """class OrderService:
    def load(self):
        local = 1
        return local

    def save(self):
        return 2


def helper():
    return 3
"""

MARKDOWN = "# Guide\n\n## Install\n\nText.\n\n## Usage\n\n### Advanced\n\nMore.\n"

FASTAPI = (
    "from fastapi import FastAPI\n"
    "app = FastAPI()\n"
    "@app.get('/cards/{card_id}')\n"
    "def read_card(card_id: str):\n"
    "    return {'id': card_id}\n"
)

PYPROJECT = """[project]
name = "fixture"
version = "0.1"
dependencies = []
"""


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "commit.gpgsign=false", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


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


def _repo(tmp_path: Path, files: dict[str, str]) -> tuple[Path, Path]:
    cache = tmp_path / "cache"
    repo = tmp_path / "repo"
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "MIMRY Test")
    _git(repo, "config", "user.email", "test@example.com")
    assert _mimry(repo, cache, "init").returncode == 0
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "Initial commit")
    assert _mimry(repo, cache, "index").returncode == 0
    return repo, cache


def _json(repo: Path, cache: Path, *args: str) -> dict:
    res = _mimry(repo, cache, "outline", *args, "--json")
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


def _rows(payload: dict) -> list[tuple]:
    return [(r["name"], r["depth"], r["line_start"], r["line_end"]) for r in payload["symbols"]]


def test_python_class_nests_methods_and_leaves_out_locals(tmp_path):
    repo, cache = _repo(tmp_path, {"app/orders.py": ORDERS, "pyproject.toml": PYPROJECT})

    payload = _json(repo, cache, "app/orders.py")

    assert payload["path"] == "app/orders.py"
    assert payload["language"] == "python"
    assert _rows(payload) == [
        ("OrderService", 0, 1, 7),
        ("load", 1, 2, 4),
        ("save", 1, 6, 7),
        ("helper", 0, 10, 11),
    ]


def test_text_output_indents_by_depth_and_ranges(tmp_path):
    repo, cache = _repo(tmp_path, {"app/orders.py": ORDERS, "pyproject.toml": PYPROJECT})

    res = _mimry(repo, cache, "outline", "app/orders.py")

    assert res.returncode == 0, res.stderr
    assert res.stdout.splitlines() == [
        "app/orders.py (4 symbols)",
        "",
        "  class OrderService  1-7",
        "    method load  2-4",
        "    method save  6-7",
        "  function helper  10-11",
    ]


def test_markdown_headings_nest_by_their_section(tmp_path):
    repo, cache = _repo(tmp_path, {"docs/guide.md": MARKDOWN})

    payload = _json(repo, cache, "docs/guide.md")

    assert _rows(payload) == [
        ("Guide", 0, 1, 11),
        ("Install", 1, 3, 6),
        ("Usage", 1, 7, 11),
        ("Advanced", 2, 9, 11),
    ]


def test_framework_endpoint_appears_once(tmp_path):
    repo, cache = _repo(tmp_path, {"api.py": FASTAPI, "pyproject.toml": PYPROJECT})

    payload = _json(repo, cache, "api.py")

    names = [r["name"] for r in payload["symbols"]]
    assert names.count("read_card") == 1


def test_suffix_names_one_indexed_file(tmp_path):
    repo, cache = _repo(tmp_path, {"app/orders.py": ORDERS, "pyproject.toml": PYPROJECT})

    payload = _json(repo, cache, "orders.py")

    assert payload["path"] == "app/orders.py"


def test_ambiguous_suffix_lists_the_matches_and_exits_1(tmp_path):
    repo, cache = _repo(
        tmp_path,
        {"app/orders.py": ORDERS, "api/orders.py": ORDERS, "pyproject.toml": PYPROJECT},
    )

    res = _mimry(repo, cache, "outline", "orders.py", "--json")
    payload = json.loads(res.stdout)

    assert res.returncode == 1, res.stderr
    assert payload["error"]["code"] == "ambiguous_file"
    assert payload["error"]["candidates"] == ["api/orders.py", "app/orders.py"]
    assert "symbols" in payload and payload["symbols"] == []


def test_unknown_file_suggests_the_closest_indexed_path(tmp_path):
    repo, cache = _repo(tmp_path, {"app/orders.py": ORDERS, "pyproject.toml": PYPROJECT})

    res = _mimry(repo, cache, "outline", "app/ordrs.py")

    assert res.returncode == 1, res.stderr
    assert "app/ordrs.py is not in the index." in res.stdout
    assert "Did you mean:" in res.stdout
    assert "app/orders.py" in res.stdout


def test_json_has_the_documented_shape(tmp_path):
    repo, cache = _repo(tmp_path, {"app/orders.py": ORDERS, "pyproject.toml": PYPROJECT})

    payload = _json(repo, cache, "app/orders.py")

    assert set(payload) == {"path", "language", "symbols"}
    assert all(
        set(row) == {"name", "kind", "line_start", "line_end", "depth"}
        for row in payload["symbols"]
    )


def test_file_with_no_symbols_says_so_and_exits_0(tmp_path):
    repo, cache = _repo(tmp_path, {"notes.txt": "plain words\n", "pyproject.toml": PYPROJECT})

    res = _mimry(repo, cache, "outline", "notes.txt")

    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "No symbols in notes.txt."


def test_mcp_outline_returns_the_same_payload_as_the_cli(tmp_path, monkeypatch):
    repo, cache = _repo(tmp_path, {"app/orders.py": ORDERS, "pyproject.toml": PYPROJECT})
    monkeypatch.setenv("MIMRY_CACHE_HOME", str(cache))
    via_cli = _json(repo, cache, "app/orders.py")

    via_mcp = mcp_tools.mimry_outline("app/orders.py", root=str(repo))

    assert via_mcp == via_cli


def test_a_blank_file_is_a_usage_error(tmp_path):
    repo, cache = _repo(tmp_path, {"app/orders.py": ORDERS, "pyproject.toml": PYPROJECT})

    res = _mimry(repo, cache, "outline", " ")

    assert res.returncode == 2
    assert "Give a file path" in res.stdout + res.stderr
    assert mcp_tools.mimry_outline("", root=str(repo))["error"]["code"] == "empty_file"


def test_a_path_typed_in_another_case_is_found(tmp_path):
    repo, cache = _repo(tmp_path, {"app/orders.py": ORDERS, "pyproject.toml": PYPROJECT})

    res = _mimry(repo, cache, "outline", "APP/ORDERS.PY")

    assert res.returncode == 0, res.stderr
    assert "not in the index" not in res.stdout


@pytest.mark.skipif(sys.platform in ("win32", "darwin"), reason="needs a case-sensitive disk")
def test_two_paths_that_differ_only_in_case_are_not_guessed(tmp_path):
    repo, cache = _repo(
        tmp_path, {"app/Orders.py": ORDERS, "app/orders.py": ORDERS, "pyproject.toml": PYPROJECT}
    )

    res = _mimry(repo, cache, "outline", "APP/ORDERS.PY")

    assert res.returncode == 1
    assert "APP/ORDERS.PY is not in the index." in res.stdout


def test_a_function_inside_a_class_is_outlined_as_a_method(tmp_path):
    store = (
        "class Store:\n    def save(self, o):\n        return o\n\n\ndef save(x):\n    return x\n"
    )
    repo, cache = _repo(tmp_path, {"app/store.py": store, "pyproject.toml": PYPROJECT})

    symbols = _json(repo, cache, "app/store.py")["symbols"]

    assert [(s["name"], s["kind"]) for s in symbols] == [
        ("Store", "class"),
        ("save", "method"),
        ("save", "function"),
    ]
