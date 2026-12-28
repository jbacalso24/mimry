"""A compiler's SCIP index settles calls MIMRY can only guess (#705)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from mimry.commands import cmd_init
from mimry.core.scip import ScipError, ScipIndex
from mimry.lifecycle import refresh_if_stale
from mimry.storage import load_pointer

REPO = {
    "stores.py": "class Users:\n    def find(self):\n        return 1\n\n\n"
    "class Orders:\n    def find(self):\n        return 2\n",
    # Neither the type of `store` nor of `client` can be read.
    "app.py": "def handler(store, client):\n    store.find()\n    return 1\n\n\n"
    "def fetch(store, client):\n    client.find()\n",
}
PREFIX = "scip-python python shop 1.0 "
ORDERS_FIND = f"{PREFIX}`stores`/Orders#find()."


def _varint(value: int) -> bytes:
    out = b""
    while value > 0x7F:
        out += bytes([value & 0x7F | 0x80])
        value >>= 7
    return out + bytes([value])


def _field(number: int, value: int | bytes) -> bytes:
    if isinstance(value, int):
        return _varint(number << 3) + _varint(value)
    return _varint(number << 3 | 2) + _varint(len(value)) + value


def _scip(documents: dict[str, list[tuple[str, int, bool]]]) -> bytes:
    """An index with (symbol, line, is a definition) per file."""
    out = _field(1, _field(3, b"file:///shop"))
    for path, rows in documents.items():
        body = _field(1, path.encode())
        for symbol, line, defines in rows:
            at = _varint(line - 1) + _varint(4) + _varint(300)
            body += _field(
                2, _field(1, at) + _field(2, symbol.encode()) + (_field(3, 1) if defines else b"")
            )
        out += _field(2, body)
    return out


INDEX = _scip(
    {
        "app.py": [
            ("local 3", 2, False),
            (ORDERS_FIND, 2, False),
            ("scip-python python httpx 0.27 `httpx`/Client#find().", 7, False),
        ],
        "stores.py": [
            (f"{PREFIX}`stores`/Users#find().", 2, True),
            (ORDERS_FIND, 7, True),
        ],
    }
)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("MIMRY_CACHE_HOME", str(tmp_path / "cache"))
    root = tmp_path / "repo"
    root.mkdir()
    for rel, text in REPO.items():
        (root / rel).write_text(text, encoding="utf-8")
        os.utime(root / rel, (1_700_000_000, 1_700_000_000))
    assert cmd_init(SimpleNamespace(root=root, root_type="repo", skip_graph=True)) == 0
    refresh_if_stale(root, include_missing=True)
    return root


def _links(root: Path) -> set[tuple[str, int, str]]:
    """(caller, line of the target, how it was linked) of each call."""
    index = Path(load_pointer(root)["indexPath"])
    graph = json.loads((index / "graph.json").read_text(encoding="utf-8"))
    symbols = [
        json.loads(line)
        for line in (index / "symbols.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    by_id = {f"symbol:{s['symbol_id']}": s for s in symbols}
    return {
        (by_id[e["source"]]["name"], by_id[e["target"]]["line_start"], e.get("resolved_by"))
        for e in graph["edges"]
        if e["relation"] == "calls"
    }


def test_the_index_settles_guesses_and_leaves_with_it(repo):
    before = _links(repo)
    assert ("handler", 7, "scip") not in before

    (repo / "index.scip").write_bytes(INDEX)
    assert refresh_if_stale(repo) is not None
    # `client.find()` is a library's, so it links to nothing here.
    assert _links(repo) == {("handler", 7, "scip")}
    assert refresh_if_stale(repo) is None

    (repo / "index.scip").unlink()
    assert refresh_if_stale(repo) is not None
    assert _links(repo) == before


def test_a_file_edited_since_is_read_from_its_source(repo):
    before = _links(repo)
    (repo / "index.scip").write_bytes(INDEX)
    os.utime(repo / "index.scip", (1_600_000_000, 1_600_000_000))

    refresh_if_stale(repo)

    assert _links(repo) == before


@pytest.mark.parametrize("data", [b"not a scip index", INDEX[:-3], b"\xff" * 40])
def test_a_broken_index_is_named_and_ignored(repo, capsys, data):
    before = _links(repo)
    (repo / "index.scip").write_bytes(data)

    refresh_if_stale(repo)

    out = capsys.readouterr()
    assert "index.scip could not be read" in out.out + out.err
    assert _links(repo) == before


def test_a_definition_in_an_edited_file_is_not_taken_for_a_library():
    assert ScipIndex(INDEX, {}, {"app.py", "stores.py"}).targets("app.py", 7, "find") == []
    assert ScipIndex(INDEX, {}, {"app.py"}).targets("app.py", 2, "find") is None


def test_paths_outside_the_repository_are_left_out():
    data = _scip({"../secrets.py": [(ORDERS_FIND, 1, False)], "a.py": []})
    index = ScipIndex(data, {}, {"a.py"})
    assert index.targets("../secrets.py", 1, "find") is None
    with pytest.raises(ScipError):
        ScipIndex(b"\x0a\xff", {}, set())
