"""Unit tests for the repo-task benchmark: task generation, runner and
scorer."""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPOTASKS = Path(__file__).resolve().parents[1] / "benchmarks" / "repotasks"
sys.path.insert(0, str(REPOTASKS))

import make_tasks  # noqa: E402
import run  # noqa: E402
import score  # noqa: E402


def test_clean_subject_removes_refs_tags_and_prefix():
    assert make_tasks.clean_subject("fix(parser): handle empty input (#123)") == (
        "handle empty input"
    )
    assert make_tasks.clean_subject("[WIP] Add validation for --line-ranges (#4421)") == (
        "Add validation for --line-ranges"
    )
    assert make_tasks.clean_subject("Fix the BatchingSink dropping an event #2268") == (
        "Fix the BatchingSink dropping an event"
    )


def test_word_count_needs_four_real_words():
    assert make_tasks.word_count("handle empty input") == 3
    assert make_tasks.word_count("handle empty input now") == 4
    assert make_tasks.word_count("- : ;") == 0


@pytest.mark.parametrize(
    "subject",
    [
        "chore(deps): bump actions/checkout from 4 to 5",
        'Revert "fix the thing now"',
        "Format the entire codebase with black",
        "docs: explain the cache layout in detail",
        "CI",
        "bump",
    ],
)
def test_banned_subjects_are_dropped(subject):
    assert make_tasks.is_banned(subject)


@pytest.mark.parametrize(
    "subject",
    [
        "fix: handle empty input in parser",
        "Formatter handles tabs in strings",
        "Improve util ranking output",
    ],
)
def test_ordinary_subjects_are_kept(subject):
    assert not make_tasks.is_banned(subject)


@pytest.mark.parametrize(
    ("path", "language", "kept"),
    [
        ("src/black/ranges.py", "python", True),
        ("gson/src/main/java/com/google/gson/Foo.java", "java", True),
        ("src/terminal.ts", "typescript", True),
        ("src/Serilog/Core/Logger.cs", "csharp", True),
        ("tests/test_ranges.py", "python", False),
        ("docs/conf.py", "python", False),
        ("gson/src/test/java/com/google/gson/FooTest.java", "java", False),
        ("src/Serilog.Tests/LoggerTests.cs", "csharp", False),
        ("src/core_test.go", "go", False),
        ("src/pb/msg.pb.go", "go", False),
        ("src/types.d.ts", "typescript", False),
        ("src/Program.Designer.cs", "csharp", False),
        (".github/workflows/ci.py", "python", False),
        ("README.md", "python", False),
        ("package-lock.json", "typescript", False),
    ],
)
def test_is_source_keeps_code_and_drops_tests_docs_generated(path, language, kept):
    assert make_tasks.is_source(path, language) is kept


def _git(repo: Path, *args: str, date: str | None = None) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
    }
    if date:
        env["GIT_AUTHOR_DATE"] = date
        env["GIT_COMMITTER_DATE"] = date
    result = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, check=True, text=True, env=env
    )
    return result.stdout.strip()


def _commit(repo: Path, files: dict[str, str], subject: str, date: str) -> str:
    for path, text in files.items():
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", subject, date=date)
    return _git(repo, "rev-parse", "HEAD")


def _tiny_repo(path: Path) -> str:
    """A small history; returns the snapshot sha, the last commit before
    2026-03-01."""
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "main")
    base = {
        "src/app/core.py": "a\n",
        "src/app/util.py": "b\n",
        "src/app/a.py": "a\n",
        "src/app/b.py": "b\n",
        "src/app/c.py": "c\n",
        "src/app/d.py": "d\n",
        "tests/test_core.py": "t\n",
        "docs/guide.md": "g\n",
    }
    snapshot = _commit(path, base, "initial import of the app", "2025-06-01T10:00:00Z")
    _commit(
        path,
        {"src/app/core.py": "a2\n", "tests/test_core.py": "t2\n"},
        "fix(core): handle empty input in parser (#12)",
        "2026-04-02T10:00:00Z",
    )
    _commit(
        path,
        {"src/app/new.py": "n\n", "src/app/core.py": "a3\n"},
        "Add a brand new module for config (#13)",
        "2026-05-03T10:00:00Z",
    )
    _commit(
        path,
        {
            "src/app/a.py": "a4\n",
            "src/app/b.py": "b4\n",
            "src/app/c.py": "c4\n",
            "src/app/d.py": "d4\n",
        },
        "Rename the four helper modules together",
        "2026-05-10T10:00:00Z",
    )
    _commit(
        path, {"src/app/core.py": "a5\n"}, "chore: bump everything now", "2026-06-01T10:00:00Z"
    )
    _commit(
        path,
        {"src/app/util.py": "b6\n", "docs/guide.md": "g6\n"},
        "Improve util ranking output",
        "2026-07-01T10:00:00Z",
    )
    _commit(path, {"src/app/util.py": "b7\n"}, "short one", "2026-07-05T10:00:00Z")
    _commit(
        path, {"src/app/core.py": "a8\n"}, "Tidy up the core module later", "2026-10-02T10:00:00Z"
    )
    return snapshot


def test_tasks_keep_source_only_and_record_drops(tmp_path):
    repo = tmp_path / "tiny"
    snapshot = _tiny_repo(repo)
    tasks, info = make_tasks.tasks_for_repo(
        repo, "example/tiny", "python", snapshot, "2026-09-30", "HEAD"
    )
    assert [(t["query"], t["gold"]) for t in tasks] == [
        ("handle empty input in parser", ["src/app/core.py"]),
        ("Improve util ranking output", ["src/app/util.py"]),
    ]
    assert info["commits_in_window"] == 6
    assert info["dropped"] == {
        "banned_subject": 1,
        "source_file_count": 1,
        "source_not_at_snapshot": 1,
        "subject_too_short": 1,
    }


def test_make_tasks_is_deterministic_and_checks_the_snapshot(tmp_path):
    clones = tmp_path / "clones"
    snapshot = _tiny_repo(clones / "example_tiny")
    spec = {
        "window_end": "2026-09-30",
        "snapshot_before": "2026-03-01",
        "repos": [
            {"name": "example/tiny", "language": "python", "snapshot": snapshot, "backups": []}
        ],
    }
    first, _ = make_tasks.build(clones, spec, ref="HEAD")
    second, _ = make_tasks.build(clones, spec, ref="HEAD")
    assert make_tasks.render_tasks(first) == make_tasks.render_tasks(second)
    digest = hashlib.sha256(make_tasks.render_tasks(first)).hexdigest()
    assert digest == hashlib.sha256(make_tasks.render_tasks(second)).hexdigest()

    spec["repos"][0]["snapshot"] = "0" * 40
    with pytest.raises(SystemExit, match="snapshot resolves to"):
        make_tasks.build(clones, spec, ref="HEAD")


def test_rank_keeps_existing_files_and_counts_the_rest(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x\n", encoding="utf-8")
    ranked, dropped = run.rank(
        ["src\\a.py", "./src/a.py", "missing.py", "../outside.py", "src/a.py", ""], tmp_path
    )
    assert ranked == ["src/a.py"]
    assert dropped == 2


def test_cmd_argv_keeps_query_as_one_item(tmp_path):
    target = run.Target(tmp_path, tmp_path, "python")
    query = 'say "hi"; touch pwned.txt'
    argv = run.cmd_argv("tool --q={query} {repo}", target, query)
    assert argv == ["tool", f"--q={query}", str(tmp_path)]


def test_cmd_adapter_passes_hostile_query_without_a_shell(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    marker = repo / "pwned.txt"
    query = f"x \"y\"; {sys.executable} -c \"open(r'{marker}','w')\""
    python = Path(sys.executable).as_posix()
    template = f'"{python}" -c "import sys; print(sys.argv[1])" {{query}}'
    ranked, stdout, dropped = run.Cmd(template, None).query(
        run.Target(repo, tmp_path, "python"), query
    )
    assert stdout.rstrip("\n") == query
    assert ranked == []
    assert dropped == 1
    assert not marker.exists()


def test_distinct_words_drop_short_and_stopwords():
    assert run.distinct_words("Fix the tab width, when fixing tab") == [
        "fix",
        "tab",
        "width",
        "fixing",
    ]


def _record(ranked, gold):
    return {"ranked": ranked, "gold": gold, "latency_ms": 1.0, "output_tokens": 2}


def test_metrics_on_hand_computed_ranking():
    metrics = score.task_metrics(_record(["a.py", "b.py", "c.py", "d.py"], ["c.py", "x.py"]))
    assert metrics["Hit@1"] == 0.0
    assert metrics["Hit@5"] == 1.0
    assert metrics["Hit@10"] == 1.0
    assert metrics["Recall@5"] == 0.5
    assert metrics["Recall@10"] == 0.5
    assert metrics["MRR"] == pytest.approx(1 / 3)


def test_metrics_on_a_miss_and_on_a_perfect_hit():
    miss = score.task_metrics(_record(["a.py", "b.py"], ["z.py"]))
    assert (miss["Hit@1"], miss["Hit@5"], miss["Hit@10"], miss["MRR"]) == (0, 0, 0, 0)
    ranked = [f"f{i}.py" for i in range(10)]
    hit = score.task_metrics(_record(ranked, ["f0.py", "f1.py"]))
    assert hit["Hit@1"] == 1.0
    assert hit["Recall@5"] == 1.0
    assert hit["MRR"] == 1.0


def test_p95_is_nearest_rank_and_median_is_plain():
    values = list(range(1, 21))
    assert score.p95(values) == 19
    assert score.column_value("Latency median (ms)", values) == 10.5


def test_mcnemar_exact_on_known_tables():
    assert score.mcnemar_exact(5, 0) == pytest.approx(0.0625)
    assert score.mcnemar_exact(4, 1) == pytest.approx(0.375)
    assert score.mcnemar_exact(3, 3) == 1.0
    assert score.mcnemar_exact(0, 0) == 1.0


def test_keyword_ranks_by_distinct_words_then_count(tmp_path):
    (tmp_path / "a.py").write_text("Parser parser parser\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("parser empty input\n", encoding="utf-8")
    (tmp_path / "c.py").write_text("parsers only\n", encoding="utf-8")
    (tmp_path / "notes.md").write_text("parser empty input\n", encoding="utf-8")
    target = run.Target(tmp_path, tmp_path, "python")
    ranked, _, dropped = run.Keyword().query(target, "parser empty input")
    assert ranked == ["b.py", "a.py"]
    assert dropped == 0
