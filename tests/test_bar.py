"""What `mimry stats --bar` tells the Claude Code status bar (#633)."""

from __future__ import annotations

import json

from test_mimry_cli import run_cli

from mimry import bar, session


def _edit(root, path, **extra):
    session.log_file_event(root, "s1", "changed", [path], **extra)


def test_hit_rate_counts_edits_made_after_an_answer(tmp_path):
    (tmp_path / ".mimry").mkdir()
    for name in ("early.py", "a.py", "f.py", "new.py"):
        (tmp_path / name).write_text("x = 1\n", encoding="utf-8")
    _edit(tmp_path, "early.py")
    shown = ["a.py", "b.py", "c.py", "d.py", "e.py", "f.py"]
    session.record_query(tmp_path, "email validation", shown, session="s1")
    session.log_searches(tmp_path, "s1", ["mimry", "grep"])
    session.log_searches(tmp_path, "other", ["grep"])
    _edit(tmp_path, "a.py")
    # Sixth in the answer, so not in its top 5.
    _edit(tmp_path, "f.py")
    _edit(tmp_path, "new.py", new=True)
    _edit(tmp_path, "new.py")

    task = bar.bar_report(tmp_path, "s1")["task"]

    assert (task["edited"], task["hits"]) == (2, 1)
    assert (task["mimry"], task["grep"]) == (1, 1)
    assert task["query"] == "email validation"
    assert task["top"] == shown[:5]


def test_the_index_state_goes_from_not_set_up_to_stale(tmp_path):
    repo, cache = tmp_path / "repo", tmp_path / "cache"
    repo.mkdir()
    (repo / "a.py").write_text("def a(): ...\n", encoding="utf-8")

    def index():
        result = run_cli(repo, cache, "stats", "--bar", "--session", "s1")
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)["index"]

    assert index()["state"] == "not set up"
    assert not (repo / ".mimry").exists()
    run_cli(repo, cache, "init")
    run_cli(repo, cache, "index")
    fresh = index()
    assert (fresh["state"], fresh["files"], fresh["changed"]) == ("fresh", 1, 0)
    # The progress file is only there while an index run is.
    assert not (repo / ".mimry" / "progress").exists()
    (repo / "a.py").write_text("def b(): ...\n", encoding="utf-8")
    stale = index()
    assert (stale["state"], stale["changed"]) == ("stale", 1)
