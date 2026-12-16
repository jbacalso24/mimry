"""Build tasks.jsonl and tasks.manifest.json from the pinned repos.

Run from the repo root:

    uv run python benchmarks/repotasks/make_tasks.py --clones
    C:/tmp/benchrepos

PROTOCOL.md states the rules. A commit becomes a task when it changes
1 to 3 source files, every one of them exists at the snapshot, and its
subject has at least four words after cleaning and is not a banned kind
of change. The output is deterministic: it reads no clock and no random
numbers, so the same clones always give the same bytes.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import tempfile
from collections import Counter
from pathlib import Path, PurePosixPath

GENERATOR_VERSION = "1"
HERE = Path(__file__).resolve().parent
REPOS_PATH = HERE / "repos.json"

PER_REPO_CAP = 50
MIN_SOURCE_FILES = 1
MAX_SOURCE_FILES = 3
MIN_WORDS = 4
# A primary under this many tasks yields to its first big-enough backup.
MIN_TASKS = 15

SOURCE_EXTENSIONS = {
    "python": (".py",),
    "typescript": (".ts", ".tsx"),
    "go": (".go",),
    "java": (".java",),
    "csharp": (".cs",),
    "rust": (".rs",),
}
# Directories never holding gold: tests, docs, generated code and CI.
EXCLUDED_DIRS = {
    "test",
    "tests",
    "__tests__",
    "spec",
    "specs",
    "testdata",
    "testing",
    "fixtures",
    "docs",
    "doc",
    "generated",
    ".github",
    ".circleci",
}
# Test and generated file names, matched on the lower-cased name.
EXCLUDED_NAME = re.compile(
    r"_test\.go$|\.test\.[jt]sx?$|\.spec\.[jt]sx?$|^test_|_test\.py$|tests?\.(java|cs)$"
    r"|\.d\.ts$|\.designer\.cs$|\.g\.cs$|\.generated\.|_generated\.|\.pb\.go$|_pb2\.py$"
)
# A subject that starts with, or only has, these words is not a feature.
BANNED_WORDS = {
    "bump",
    "release",
    "version",
    "changelog",
    "merge",
    "revert",
    "typo",
    "lint",
    "format",
    "chore",
    "docs",
    "deps",
    "ci",
}


def is_source(path: str, language: str) -> bool:
    """True for a code file of the language that is not a test, doc or
    generated file."""
    pure = PurePosixPath(path)
    if not pure.name.endswith(SOURCE_EXTENSIONS[language]):
        return False
    for part in pure.parts[:-1]:
        lowered = part.lower()
        if lowered in EXCLUDED_DIRS or lowered.endswith((".test", ".tests")):
            return False
    return EXCLUDED_NAME.search(pure.name.lower()) is None


def _strip_refs(subject: str) -> str:
    """Drop PR numbers and bracketed tags; the type prefix stays for
    is_banned."""
    text = re.sub(r"\(#\d+\)", " ", subject)
    text = re.sub(r"#\d+", " ", text)
    return re.sub(r"\[[^\]]*\]", " ", text)


def clean_subject(subject: str) -> str:
    """The query: the subject without PR refs, tags or a
    conventional-commit prefix."""
    text = re.sub(r"\(\s*\)", " ", _strip_refs(subject))
    text = re.sub(r"^\s*[A-Za-z]+(\([^)]*\))?!?:\s*", "", text)
    return " ".join(text.split())


def is_banned(subject: str) -> bool:
    """True when the subject starts with, or consists only of, a banned
    word.

    The type of a conventional commit counts as the first word, so
    "chore(deps): ..." is banned even though its prefix is stripped from
    the query.
    """
    head = re.findall(r"[a-z]+", _strip_refs(subject).lower())
    words = re.findall(r"[a-z]+", clean_subject(subject).lower())
    if not head:
        return False
    return head[0] in BANNED_WORDS or (bool(words) and all(w in BANNED_WORDS for w in words))


def word_count(text: str) -> int:
    return sum(1 for word in text.split() if re.search(r"[A-Za-z0-9]", word))


def slug(name: str) -> str:
    return name.replace("/", "_")


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        check=True,
        encoding="utf-8",
        errors="replace",
    )
    return result.stdout


def ensure_clone(clones: Path, name: str) -> Path:
    """A full-history clone without blobs; blobs are fetched only when
    read."""
    path = clones / slug(name)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                "git",
                "clone",
                "-q",
                "--filter=blob:none",
                "--no-checkout",
                f"https://github.com/{name}.git",
                str(path),
            ],
            check=True,
        )
    return path


def resolve_snapshot(repo: Path, ref: str, before: str) -> str:
    return git(repo, "rev-list", "-1", f"--before={before}", ref).strip()


def snapshot_files(repo: Path, snapshot: str) -> set[str]:
    return set(filter(None, git(repo, "ls-tree", "-r", "-z", "--name-only", snapshot).split("\0")))


def window_commits(repo: Path, snapshot: str, window_end: str, ref: str) -> list[str]:
    """Default-branch commits after the snapshot, oldest first, no
    merges."""
    return git(
        repo,
        "rev-list",
        "--reverse",
        "--first-parent",
        "--no-merges",
        f"--until={window_end} 23:59:59",
        f"{snapshot}..{ref}",
    ).split()


def changed_files(repo: Path, sha: str) -> list[str]:
    output = git(
        repo,
        "diff-tree",
        "--root",
        "--no-commit-id",
        "-r",
        "-z",
        "--no-renames",
        "--name-only",
        sha,
    )
    return [path for path in output.split("\0") if path]


def tasks_for_repo(
    repo: Path, name: str, language: str, snapshot: str, window_end: str, ref: str
) -> tuple[list[dict], dict]:
    """Tasks for one repo, earliest first, stopping at the cap."""
    at_snapshot = snapshot_files(repo, snapshot)
    commits = window_commits(repo, snapshot, window_end, ref)
    dropped: Counter[str] = Counter()
    tasks: list[dict] = []
    scanned = 0
    for sha in commits:
        if len(tasks) >= PER_REPO_CAP:
            break
        scanned += 1
        gold = sorted({path for path in changed_files(repo, sha) if is_source(path, language)})
        if not MIN_SOURCE_FILES <= len(gold) <= MAX_SOURCE_FILES:
            dropped["source_file_count"] += 1
            continue
        if any(path not in at_snapshot for path in gold):
            dropped["source_not_at_snapshot"] += 1
            continue
        subject = git(repo, "log", "-1", "--format=%s", sha).strip()
        if is_banned(subject):
            dropped["banned_subject"] += 1
            continue
        query = clean_subject(subject)
        if word_count(query) < MIN_WORDS:
            dropped["subject_too_short"] += 1
            continue
        tasks.append({"repo": name, "sha": sha, "query": query, "gold": gold})
    info = {
        "snapshot": snapshot,
        "commits_in_window": len(commits),
        "commits_scanned": scanned,
        "kept": len(tasks),
        "dropped": dict(sorted(dropped.items())),
    }
    return tasks, info


def _checked_tasks(clones: Path, entry: dict, spec: dict, ref: str) -> tuple[list[dict], dict]:
    repo = ensure_clone(clones, entry["name"])
    resolved = resolve_snapshot(repo, ref, spec["snapshot_before"])
    if resolved != entry["snapshot"]:
        raise SystemExit(
            f"{entry['name']}: snapshot resolves to {resolved}, "
            f"repos.json says {entry['snapshot']}"
        )
    return tasks_for_repo(
        repo, entry["name"], entry["language"], entry["snapshot"], spec["window_end"], ref
    )


def build(clones: Path, spec: dict, ref: str = "origin/HEAD") -> tuple[list[dict], dict]:
    """All tasks in repos.json order, with backups in place of short
    primaries."""
    tasks: list[dict] = []
    repos: dict[str, dict] = {}
    for entry in spec["repos"]:
        primary_tasks, info = _checked_tasks(clones, entry, spec, ref)
        used, used_tasks, role = entry["name"], primary_tasks, "primary"
        tried: dict[str, int] = {}
        if len(primary_tasks) < MIN_TASKS:
            for backup in entry.get("backups", []):
                backup_tasks, backup_info = _checked_tasks(clones, backup, spec, ref)
                tried[backup["name"]] = len(backup_tasks)
                if len(backup_tasks) >= MIN_TASKS:
                    used, used_tasks, role = backup["name"], backup_tasks, "backup"
                    info = backup_info
                    break
        tasks.extend(used_tasks)
        repos[entry["name"]] = {
            "used": used,
            "role": role,
            "primary_tasks": len(primary_tasks),
            "tasks": len(used_tasks),
            "below_minimum": len(used_tasks) < MIN_TASKS,
            "backups_tried": tried,
            **info,
        }
    return tasks, repos


def render_tasks(tasks: list[dict]) -> bytes:
    lines = "".join(json.dumps(task, ensure_ascii=False) + "\n" for task in tasks)
    return lines.encode("utf-8")


def manifest(spec: dict, tasks_bytes: bytes, repos: dict, tasks: list[dict]) -> dict:
    return {
        "generator": "benchmarks/repotasks/make_tasks.py",
        "generator_version": GENERATOR_VERSION,
        "window_end": spec["window_end"],
        "snapshot_before": spec["snapshot_before"],
        "filters": {
            "source_files": f"{MIN_SOURCE_FILES} to {MAX_SOURCE_FILES} per commit",
            "source_at_snapshot": "every gold file exists at the snapshot",
            "min_words": MIN_WORDS,
            "banned_words": sorted(BANNED_WORDS),
            "per_repo_cap": PER_REPO_CAP,
            "min_tasks_before_backup": MIN_TASKS,
        },
        "tasks_total": len(tasks),
        "tasks_sha256": hashlib.sha256(tasks_bytes).hexdigest(),
        "repos": repos,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--clones",
        type=Path,
        default=Path(tempfile.gettempdir()) / "benchrepos",
        help="Where the clones live (default: a benchrepos folder in the temp dir)",
    )
    parser.add_argument("--repos", type=Path, default=REPOS_PATH)
    parser.add_argument("--out", type=Path, default=HERE, help="Where to write the two files")
    args = parser.parse_args(argv)

    spec = json.loads(args.repos.read_text(encoding="utf-8"))
    tasks, repos = build(args.clones, spec)
    tasks_bytes = render_tasks(tasks)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "tasks.jsonl").write_bytes(tasks_bytes)
    body = manifest(spec, tasks_bytes, repos, tasks)
    (args.out / "tasks.manifest.json").write_text(
        json.dumps(body, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    for name, info in repos.items():
        print(f"{name}: {info['tasks']} tasks (used {info['used']}, {info['role']})")
    print(f"total: {len(tasks)} tasks, sha256 {body['tasks_sha256']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
