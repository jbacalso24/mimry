from __future__ import annotations

import pytest

from mimry.state import StateCorruptionError
from mimry.storage import load_jsonl


def test_load_jsonl_reads_rows_and_skips_blank_lines(tmp_path):
    path = tmp_path / "rows.jsonl"
    path.write_text('{"a": 1}\n\n{"b": [2, 3]}\n', encoding="utf-8")

    assert load_jsonl(path) == [{"a": 1}, {"b": [2, 3]}]


@pytest.mark.parametrize("text", ['{"a": 1}\n{"b": \n', '{"a": 1}, {"b": 2}\n', "{not json\n"])
def test_load_jsonl_refuses_a_damaged_line(tmp_path, text):
    path = tmp_path / "rows.jsonl"
    path.write_text(text, encoding="utf-8")

    with pytest.raises(StateCorruptionError):
        load_jsonl(path)
