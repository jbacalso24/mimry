from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from mimry import mcp_tools
from mimry.queries import _linked_rows, _linked_to_named, _named_and_relevant, _named_files

ROOT = Path(__file__).resolve().parents[1]

REFUNDS = "def refund_order(order):\n    return order\n"
LEDGER = "def post_entry(entry):\n    return entry\n"
PYPROJECT = """[project]
name = "fixture"
version = "0.1"
dependencies = []

[tool.pytest.ini_options]

[dependency-groups]
dev = ["pytest"]
"""

CALLER = "from {module} import {fn}\n\n\ndef {name}():\n    return {fn}(1)\n"

FILES = {
    "billing/refunds.py": REFUNDS,
    "billing/ledger.py": LEDGER,
    "web/c1.py": CALLER.format(name="c1", module="billing.refunds", fn="refund_order"),
    "web/c2.py": CALLER.format(name="c2", module="billing.refunds", fn="refund_order"),
    "web/c3.py": CALLER.format(name="c3", module="billing.refunds", fn="refund_order"),
    "web/d1.py": CALLER.format(name="d1", module="billing.ledger", fn="post_entry"),
    "tests/test_refunds.py": (
        "from billing.refunds import refund_order\n\n\ndef test_refund():\n"
        "    assert refund_order(1) == 1\n"
    ),
    "pyproject.toml": PYPROJECT,
}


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


def _pack(repo: Path) -> str:
    return (repo / ".mimry" / "mimry-out" / "context" / "latest.md").read_text(encoding="utf-8")


def _relevant_paths(pack: str) -> list[str]:
    """Paths under ## Relevant Files, in order."""
    section = pack.split("## Relevant Files", 1)[1].split("\n## ", 1)[0]
    return [line.split("`")[1] for line in section.splitlines() if line.startswith("### ")]


def _named_paths(pack: str) -> list[str]:
    """Paths under ## Files You Named, or none without that section."""
    if "## Files You Named" not in pack:
        return []
    section = pack.split("## Files You Named", 1)[1].split("\n## ", 1)[0]
    return [line.split("`")[1] for line in section.splitlines() if line.startswith("- `")]


def test_named_files_are_shown_and_never_repeated_in_relevant_files(tmp_path):
    repo, cache = _repo(tmp_path, FILES)

    res = _mimry(
        repo,
        cache,
        "preflight",
        "refund flow",
        "--files",
        "billing/refunds.py,./billing/ledger.py",
    )

    assert res.returncode == 0, res.stderr
    pack = _pack(repo)
    assert _named_paths(pack) == ["billing/refunds.py", "billing/ledger.py"]
    relevant = _relevant_paths(pack)
    assert "billing/refunds.py" not in relevant
    assert "billing/ledger.py" not in relevant
    assert pack.index("## Files You Named") < pack.index("## Relevant Files")


def test_linked_files_come_first_and_say_how_they_link(tmp_path):
    repo, cache = _repo(tmp_path, FILES)

    assert (
        _mimry(repo, cache, "preflight", "refund flow", "--files", "billing/refunds.py").returncode
        == 0
    )

    pack = _pack(repo)
    relevant = _relevant_paths(pack)
    importers = {"web/c1.py", "web/c2.py", "web/c3.py", "tests/test_refunds.py"}
    assert set(relevant[:4]) == importers
    assert len(relevant) <= 8
    assert "Why: imports billing/refunds.py" in pack


def _tests_section(pack: str) -> str:
    if "## Tests that exercise these" not in pack:
        return ""
    return pack.split("## Tests that exercise these", 1)[1].split("\n## ", 1)[0]


def test_tests_start_from_the_named_files_not_the_top_rows(tmp_path):
    repo, cache = _repo(tmp_path, FILES)

    assert _mimry(repo, cache, "preflight", "quarterly report").returncode == 0
    assert "tests/test_refunds.py" not in _tests_section(_pack(repo))

    assert (
        _mimry(
            repo, cache, "preflight", "quarterly report", "--files", "billing/refunds.py"
        ).returncode
        == 0
    )
    assert "tests/test_refunds.py" in _tests_section(_pack(repo))


def test_unknown_path_is_named_and_the_rest_still_runs(tmp_path):
    repo, cache = _repo(tmp_path, FILES)

    res = _mimry(
        repo, cache, "preflight", "refund flow", "--files", "billing/refund.py,billing/ledger.py"
    )

    assert res.returncode == 0, res.stderr
    assert "billing/refund.py is not in the index" in res.stdout + res.stderr
    assert _named_paths(_pack(repo)) == ["billing/ledger.py"]


def test_all_unknown_paths_fail_with_suggestions_and_write_no_pack(tmp_path):
    repo, cache = _repo(tmp_path, FILES)
    context = repo / ".mimry" / "mimry-out" / "context"
    before = sorted(p.name for p in context.glob("*.md"))

    res = _mimry(repo, cache, "preflight", "refund flow", "--files", "billing/refnds.py")

    assert res.returncode == 1
    assert "billing/refnds.py is not in the index." in res.stdout
    assert "billing/refunds.py" in res.stdout
    assert sorted(p.name for p in context.glob("*.md")) == before


def test_mcp_preflight_names_the_files_not_found(tmp_path, monkeypatch):
    repo, cache = _repo(tmp_path, FILES)
    monkeypatch.setenv("MIMRY_CACHE_HOME", str(cache))

    payload = mcp_tools.mimry_preflight(
        "refund flow", root=str(repo), files=["billing/ledger.py", "billing/nope.py"]
    )

    assert payload["returncode"] == 0
    assert payload["files_not_found"] == ["billing/nope.py"]
    assert "billing/ledger.py" in [row["path"] for row in payload["results"]]


def test_without_files_there_is_no_named_section_and_no_files_key(tmp_path, monkeypatch):
    repo, cache = _repo(tmp_path, FILES)
    monkeypatch.setenv("MIMRY_CACHE_HOME", str(cache))

    assert _mimry(repo, cache, "preflight", "refund flow").returncode == 0
    payload = mcp_tools.mimry_preflight("refund flow", root=str(repo))

    assert "## Files You Named" not in _pack(repo)
    assert "files_not_found" not in payload


def _row(path: str) -> dict:
    return {"path": path, "score": 1, "reason": "name matches", "ranges": []}


def _found(*entries: tuple[str, list[str]]) -> dict:
    """Linked-file map from (file, named files it touches) pairs."""
    return {file: {named: {"imports": []} for named in names} for file, names in entries}


def test_more_named_files_first_then_rank_then_path():
    found = _found(
        ("web/a1.py", ["A"]),
        ("web/x.py", ["A", "B"]),
        ("web/b1.py", ["B"]),
        ("web/a2.py", ["A"]),
    )
    rows = _linked_rows(found, ["A", "B"], [_row("web/a2.py")], limit=8)

    # x touches two named files; a2 is ranked, so it comes before the
    # unranked one-file links, which take turns between A and B.
    assert [row["path"] for row in rows] == ["web/x.py", "web/a2.py", "web/a1.py", "web/b1.py"]


def test_one_named_file_with_many_importers_does_not_fill_every_slot():
    importers = [(f"web/a{i:02}.py", ["A"]) for i in range(10)]
    found = _found(*importers, ("web/b1.py", ["B"]), ("web/b2.py", ["B"]))

    paths = [row["path"] for row in _linked_rows(found, ["A", "B"], [], limit=8)]

    assert "web/b1.py" in paths and "web/b2.py" in paths
    assert len(paths) == 8


def test_linked_rows_say_how_each_file_is_linked():
    graph = {
        "nodes": [
            {"id": "f:refunds", "type": "file", "source_file": "billing/refunds.py"},
            {
                "id": "s:refund",
                "type": "symbol",
                "label": "refund_order",
                "source_file": "billing/refunds.py",
            },
            {"id": "f:c1", "type": "file", "source_file": "web/c1.py"},
            {"id": "s:c1", "type": "symbol", "label": "c1", "source_file": "web/c1.py"},
        ],
        "links": [
            {"source": "f:c1", "target": "f:refunds", "relation": "imports"},
            {"source": "s:c1", "target": "s:refund", "relation": "calls"},
        ],
    }

    found = _linked_to_named(graph, ["billing/refunds.py"], set())
    row = _linked_rows(found, ["billing/refunds.py"], [], limit=8)[0]

    assert row["path"] == "web/c1.py"
    assert row["evidence"] == [
        "imports billing/refunds.py",
        "calls refund_order in billing/refunds.py",
    ]
    assert row["reason"] == "; ".join(row["evidence"])


def test_a_link_names_two_symbols_and_counts_the_rest():
    found = {"web/c1.py": {"a.py": {"calls": ["one", "two\n## x", "three", "four"]}}}

    row = _linked_rows(found, ["a.py"], [], limit=8)[0]

    assert row["evidence"] == ["calls one, two\\n## x and 2 more in a.py"]


def test_excluded_files_are_never_named_or_linked():
    fresh = {
        "files": [{"rel_path": "a.py"}, {"rel_path": "b.py"}, {"rel_path": "c.py"}],
        "excluded_paths": ["b.py"],
    }
    named, missing = _named_files(Path("."), ["a.py", "b.py"], fresh)
    assert named == ["a.py"]
    assert [value for value, _ in missing] == ["b.py"]

    graph = {
        "nodes": [
            {"id": "a", "source_file": "a.py"},
            {"id": "b", "source_file": "b.py"},
        ],
        "links": [{"source": "b", "target": "a", "relation": "imports"}],
    }
    assert _linked_to_named(graph, ["a.py"], {"b.py"}) == {}


def test_stale_graph_falls_back_to_the_ranking_without_named_files(tmp_path):
    ranked = [_row("a.py"), _row("b.py"), _row("c.py")]
    fresh = {"files": [], "excluded_paths": []}
    named_rows, relevant = _named_and_relevant(
        tmp_path, fresh, {"status": "stale"}, ["a.py"], ranked, limit=8
    )

    assert [row["path"] for row in named_rows] == ["a.py"]
    assert [row["path"] for row in relevant] == ["b.py", "c.py"]
    assert all("evidence" not in row for row in relevant)


def test_files_flag_accepts_a_path_typed_in_another_case(tmp_path):
    repo, cache = _repo(tmp_path, FILES)

    res = _mimry(repo, cache, "preflight", "refund flow", "--files", "BILLING/REFUNDS.PY")

    assert res.returncode == 0, res.stdout
    assert "not in the index" not in res.stdout
    named = _pack(repo).split("## Files You Named")[1].split("## ")[0]
    assert "billing/refunds.py" in named
