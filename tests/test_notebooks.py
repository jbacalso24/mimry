from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path

from mimry.notebooks import notebook_source

ROOT = Path(__file__).resolve().parents[1]
# Built from parts so the literal never sits in a secret-looking file.
CANARY = "tomato" + "canary42"
OUTPUT_WORD = "uniqueoutputword"


def notebook(cells, language="python", indent=1, newline="\n") -> bytes:
    """A notebook as Jupyter writes it, one source line per string."""
    body = {
        "cells": cells,
        "metadata": {"kernelspec": {"language": language, "name": "python3"}},
        "nbformat": 4,
        "nbformat_minor": 5,
    }
    text = json.dumps(body, indent=indent, sort_keys=True, ensure_ascii=False) + "\n"
    return text.replace("\n", newline).encode("utf-8")


def code(source, outputs=()):
    return {
        "cell_type": "code",
        "execution_count": 1,
        "metadata": {},
        "outputs": list(outputs),
        "source": source.splitlines(keepends=True),
    }


def markdown(source):
    return {"cell_type": "markdown", "metadata": {}, "source": source.splitlines(keepends=True)}


def stream(text):
    return {"name": "stdout", "output_type": "stream", "text": text.splitlines(keepends=True)}


def line_of(data: bytes, needle: str) -> int:
    lines = data.decode("utf-8").split("\n")
    return next(i for i, line in enumerate(lines, 1) if needle in line)


def run_cli(repo: Path, cache: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["MIMRY_CACHE_HOME"] = str(cache)
    env["PYTHONPATH"] = str(ROOT / "src")
    return subprocess.run(
        [sys.executable, "-m", "mimry.cli", "--root", str(repo), *args],
        cwd=ROOT,
        env=env,
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=False,
    )


def indexed_repo(tmp_path: Path, data: bytes) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "helpers.py").write_text(
        "def load_table(name):\n    return name.upper()\n", encoding="utf-8"
    )
    (repo / "analysis.ipynb").write_bytes(data)
    cache = tmp_path / "cache"
    for args in (("init", "--skip-graph"), ("index",)):
        result = run_cli(repo, cache, *args)
        assert result.returncode == 0, result.stderr
    return repo, cache


NOTEBOOK_CODE_SOURCE = (
    "import helpers\n%matplotlib inline\n!pip install rich\n"
    "def build_report(rows):\n"
    "    %time helpers.load_table(rows)\n"
    "    return helpers.load_table(rows)\n"
    "build_report?\n"
    "build_report('x')\n"
)


NOTEBOOK = notebook([markdown("# Analysis notes\nSee the report."), code(NOTEBOOK_CODE_SOURCE)])


def test_symbols_and_callers_use_the_notebook_line_numbers(tmp_path):
    repo, cache = indexed_repo(tmp_path, NOTEBOOK)
    expected = line_of(NOTEBOOK, "def build_report")

    symbol = run_cli(repo, cache, "symbol", "build_report")
    assert f"analysis.ipynb:{expected}" in symbol.stdout, symbol.stdout

    callers = run_cli(repo, cache, "callers", "load_table")
    assert "analysis.ipynb" in callers.stdout, callers.stdout


def test_symbol_source_reads_the_code_not_the_json(tmp_path):
    repo, cache = indexed_repo(tmp_path, NOTEBOOK)

    result = run_cli(repo, cache, "symbol", "build_report", "--source")

    assert "def build_report(rows):" in result.stdout, result.stdout
    assert '"cell_type"' not in result.stdout
    assert "%time" not in result.stdout


def test_status_is_current_after_indexing(tmp_path):
    repo, cache = indexed_repo(tmp_path, NOTEBOOK)

    status = run_cli(repo, cache, "status")

    assert "up to date" in status.stdout, status.stdout


def test_outputs_are_found_nowhere_in_the_index(tmp_path):
    data = notebook(
        [code("def build_report(rows):\n    return rows\n", [stream(OUTPUT_WORD + " " + CANARY)])]
    )
    repo, cache = indexed_repo(tmp_path, data)

    for word in (OUTPUT_WORD.encode(), CANARY.encode()):
        for path in cache.rglob("*"):
            if path.is_file():
                assert word not in path.read_bytes(), path


def test_magics_shell_and_help_lines_are_blank_and_keep_the_block():
    text = notebook_source(NOTEBOOK).decode("utf-8")

    assert "%" not in text and "!pip" not in text and "?" not in text
    assert "    pass" in text.split("\n")
    ast.parse(text)


def test_ipython_lines_do_not_cost_the_python_around_them():
    source = (
        "files = !ls\nx = %time load()\n?load\nload??\n"
        "y = load()  # right?\nif x != y:\n    z = 1\n"
    )

    lines = notebook_source(notebook([code(source)])).decode("utf-8").split("\n")

    assert [line for line in lines if line] == [
        "y = load()  # right?",
        "if x != y:",
        "    z = 1",
    ]


def test_a_secret_looking_output_does_not_refuse_the_notebook(tmp_path):
    # Image data in an output can look like a secret; it is not kept.
    leaked = "-----BEGIN " + "PRIVATE KEY-----\n" + CANARY + "\n"
    data = notebook([code("def build_report(rows):\n    return rows\n", [stream(leaked)])])
    repo, cache = indexed_repo(tmp_path, data)

    symbol = run_cli(repo, cache, "symbol", "build_report", "--source")

    assert "def build_report(rows):" in symbol.stdout, symbol.stdout
    assert all(CANARY.encode() not in p.read_bytes() for p in cache.rglob("*") if p.is_file())


def test_a_notebook_over_the_size_of_a_source_file_is_indexed(tmp_path):
    plot = {"output_type": "display_data", "metadata": {}, "data": {"image/png": "A" * 1_500_000}}
    data = notebook([code("def build_report(rows):\n    return rows\n", [plot])])
    repo, cache = indexed_repo(tmp_path, data)

    assert "analysis.ipynb" in run_cli(repo, cache, "symbol", "build_report").stdout


def test_one_broken_cell_keeps_the_others():
    data = notebook(
        [
            code("def broken(:\n    pass\n"),
            code("def good():\n    return 1\n"),
        ]
    )

    text = notebook_source(data).decode("utf-8")

    assert "def good" in text
    assert "broken" not in text


def test_non_python_kernel_keeps_no_text():
    assert notebook_source(notebook([code("x = 1\n")], language="julia")) is None


def test_minified_json_keeps_no_text():
    body = {"cells": [code("x = 1\n")], "metadata": {}, "nbformat": 4, "nbformat_minor": 5}
    assert notebook_source(json.dumps(body).encode("utf-8")) is None


def test_source_as_one_string_keeps_no_text():
    cell = code("x = 1\n")
    cell["source"] = "x = 1\n"
    assert notebook_source(notebook([cell])) is None


def test_crlf_file_keeps_the_same_line_numbers():
    lf = notebook_source(NOTEBOOK).decode("utf-8").split("\n")
    crlf = notebook(
        [markdown("# Analysis notes\nSee the report."), code(NOTEBOOK_CODE_SOURCE)],
        newline="\r\n",
    )
    text = notebook_source(crlf).decode("utf-8")

    assert "\r" not in text
    assert text.split("\n").index("def build_report(rows):") == lf.index("def build_report(rows):")
