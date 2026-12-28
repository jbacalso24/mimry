"""What keeps a search on a large repository fast (#622)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from mimry import state
from mimry.commands import cmd_init
from mimry.core.artifacts import graph_path, graph_rows
from mimry.lifecycle import refresh_if_stale
from mimry.storage import load_pointer


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("MIMRY_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(state, "_VALIDATED", {})
    root = tmp_path / "repo"
    root.mkdir()
    (root / "cache.py").write_text("def evict():\n    return 1\n", encoding="utf-8")
    assert cmd_init(SimpleNamespace(root=root, root_type="repo", skip_graph=True)) == 0
    refresh_if_stale(root, include_missing=True)
    return root


def test_an_unchanged_generation_is_hashed_once(repo, monkeypatch):
    pointer = load_pointer(repo)
    hashed = []
    real = state.sha256_file
    monkeypatch.setattr(state, "sha256_file", lambda path: hashed.append(path) or real(path))

    load_pointer(repo)
    assert hashed == []

    graph = state.Path(pointer["indexPath"]) / "graph.json"
    graph.write_bytes(graph.read_bytes() + b"\n")
    with pytest.raises(state.StateCorruptionError):
        load_pointer(repo)
    # A generation that failed is not remembered as valid.
    with pytest.raises(state.StateCorruptionError):
        load_pointer(repo)


def test_the_graph_is_written_without_indentation(repo):
    text = graph_path(repo).read_text(encoding="utf-8")
    assert text.count("\n") == 1
    assert json.loads(text)["nodes"]


def test_a_large_file_is_parsed_once_per_read(monkeypatch):
    data = json.dumps(["x" * 1_000_000]).encode()
    parsed = []
    real = json.loads
    monkeypatch.setattr(state.json, "loads", lambda text: parsed.append(1) or real(text))
    with state.read_scope():
        assert state.parse_json_bytes(data) is state.parse_json_bytes(data)
    assert len(parsed) == 1
    state.parse_json_bytes(data)
    assert len(parsed) == 2


@pytest.mark.parametrize(
    ("query", "label"),
    [
        ("caching", "warmCache"),
        ("proxies", "HttpProxy"),
        ("db", "open_db"),
        ("parser", "PARSER"),
    ],
)
def test_a_label_matches_by_word_form(query, label):
    node = {"id": "symbol:1", "label": label, "norm_label": "", "source_file": "src/a.py"}
    rows = graph_rows(None, query, graph={"nodes": [node], "edges": []})
    assert [row["path"] for row in rows] == ["src/a.py"]
    assert not graph_rows(None, "unrelated", graph={"nodes": [node], "edges": []})
