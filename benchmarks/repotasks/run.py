"""Run one tool over the repo tasks and store its ranked files per task.

    uv run python benchmarks/repotasks/run.py --tool mimry \
        --out benchmarks/repotasks/results/mimry
    uv run python benchmarks/repotasks/run.py --tool keyword \
        --out benchmarks/repotasks/results/keyword
    uv run python benchmarks/repotasks/run.py --tool "cmd:<template>" \
        --out results/<name>

Each repository is checked out at its snapshot with git worktree, once
per tool, and removed afterwards. Results are written per repository,
so a partial run (--repos, --limit) can be merged later by score.py.
PROTOCOL.md states what each tool is given and what it must return.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from datetime import date
from pathlib import Path, PurePosixPath

from make_tasks import SOURCE_EXTENSIONS, ensure_clone, slug

HERE = Path(__file__).resolve().parent
TOP = 10
MIN_WORD = 3
# Words a keyword search should ignore; they match nearly every file.
STOPWORDS = frozenset(
    """a about above after again against all also am an and any are as at be because been
    before being below between both but by can could did do does doing down during each few
    for from further had has have having he her here hers him his how i if in into is it its
    itself just me more most my no nor not now of off on once only or other our out over own
    same she should so some such than that the their them then there these they this those
    through to too under until up very was we were what when where which while who whom why
    will with would you your""".split()
)
# mimry find prints "  %2d  <path>" per result.
MIMRY_RESULT = re.compile(r"^  ( \d|\d\d)  (.+)$")


class Target:
    """One repository checkout and the scratch folder a tool may write
    to."""

    def __init__(self, repo: Path, scratch: Path, language: str) -> None:
        self.repo = repo
        self.scratch = scratch
        self.language = language


def _run(argv: list[str], cwd: Path, env: dict[str, str], ok=(0,)) -> subprocess.CompletedProcess:
    # argv is always a list: no shell ever parses a query.
    result = subprocess.run(
        argv, cwd=cwd, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace"
    )
    if result.returncode not in ok:
        raise RuntimeError(f"{argv[0]} exit {result.returncode}: {result.stderr.strip()[-500:]}")
    return result


def repo_file(repo: Path, rel: str) -> bool:
    """True when rel names an existing file inside the repository."""
    try:
        (repo / rel).resolve().relative_to(repo.resolve())
    except ValueError:
        return False
    return (repo / rel).is_file()


def rank(paths: list[str], repo: Path) -> tuple[list[str], int]:
    """Normalise, de-duplicate and keep existing files; count what is
    dropped."""
    ranked: list[str] = []
    seen: set[str] = set()
    dropped = 0
    for raw in paths:
        text = raw.strip()
        if not text:
            continue
        rel = PurePosixPath(text.replace("\\", "/")).as_posix()
        if rel in seen:
            continue
        seen.add(rel)
        if repo_file(repo, rel):
            ranked.append(rel)
        else:
            dropped += 1
    return ranked[:TOP], dropped


def cmd_argv(template: str, target: Target, query: str | None) -> list[str]:
    """Split the template first, then fill placeholders inside each
    item.

    Each template item stays one argv item, so a query with quotes or
    ";"
    cannot split or run anything.
    """
    argv = []
    for item in shlex.split(template):
        item = item.replace("{repo}", str(target.repo)).replace("{out}", str(target.scratch))
        if query is not None:
            item = item.replace("{query}", query)
        argv.append(item)
    return argv


def distinct_words(query: str) -> list[str]:
    words: list[str] = []
    for word in re.findall(r"[A-Za-z0-9_]+", query.lower()):
        if len(word) >= MIN_WORD and word not in STOPWORDS and word not in words:
            words.append(word)
    return words


class Mimry:
    name = "mimry"

    def __init__(self) -> None:
        self.env = dict(os.environ)
        self.env.setdefault("MIMRY_CACHE_HOME", str(Path(tempfile.gettempdir()) / "mcbench"))
        self.env["MIMRY_NO_GLOBAL_GITIGNORE"] = "1"

    def version(self) -> str:
        return importlib.metadata.version("mimry")

    def settings(self) -> dict:
        return {"cache_home": self.env["MIMRY_CACHE_HOME"]}

    def _mimry(self, target: Target, *args: str, ok=(0,)) -> subprocess.CompletedProcess:
        argv = [sys.executable, "-m", "mimry.cli", "--root", str(target.repo), *args]
        return _run(argv, target.repo, self.env, ok)

    def setup(self, target: Target) -> str:
        init = self._mimry(target, "init")
        index = self._mimry(target, "index")
        return init.stdout + index.stdout

    def query(self, target: Target, query: str) -> tuple[list[str], str, int]:
        # find exits 1 when nothing matches: an empty ranking.
        result = self._mimry(target, "find", "--limit", str(TOP), "--", query, ok=(0, 1))
        paths = []
        for line in result.stdout.splitlines():
            match = MIMRY_RESULT.match(line)
            if match:
                paths.append(match.group(2))
        ranked, dropped = rank(paths, target.repo)
        return ranked, result.stdout, dropped


class Keyword:
    """A pure-Python keyword baseline: whole-word, case-blind counts."""

    name = "keyword"

    def __init__(self) -> None:
        self.env = dict(os.environ)

    def version(self) -> str:
        return f"keyword 1.0 (pure Python {platform.python_version()})"

    def settings(self) -> dict:
        return {"stopwords": len(STOPWORDS), "min_word": MIN_WORD}

    def setup(self, target: Target) -> str:
        return ""

    def query(self, target: Target, query: str) -> tuple[list[str], str, int]:
        extensions = SOURCE_EXTENSIONS[target.language]
        files = source_files(target.repo, extensions)
        lines: list[str] = []
        counts: dict[str, dict[str, int]] = defaultdict(dict)
        for word in distinct_words(query):
            pattern = re.compile(rf"\b{re.escape(word)}\b", re.IGNORECASE)
            for rel, text in files:
                found = len(pattern.findall(text))
                if found:
                    counts[rel][word] = found
                    lines.append(f"{word}\t{rel}\t{found}")
        scored = sorted(
            counts.items(),
            key=lambda item: (-len(item[1]), -sum(item[1].values()), item[0]),
        )
        ranked, dropped = rank([path for path, _ in scored], target.repo)
        return ranked, "\n".join(lines) + ("\n" if lines else ""), dropped


def source_files(repo: Path, extensions: tuple[str, ...]) -> list[tuple[str, str]]:
    """(path, text) for each source file, in path order."""
    found: list[tuple[str, str]] = []
    for root, dirs, names in os.walk(repo):
        # Hidden folders (.git, .mimry, .venv) are not repository code.
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in sorted(names):
            if name.endswith(extensions):
                path = Path(root) / name
                rel = path.relative_to(repo).as_posix()
                text = path.read_text(encoding="utf-8", errors="replace")
                found.append((rel, text))
    return sorted(found)


class Cmd:
    def __init__(self, template: str, setup_template: str | None) -> None:
        self.template = template
        self.setup_template = setup_template
        self.env = dict(os.environ)

    @property
    def name(self) -> str:
        return "cmd"

    def version(self) -> str:
        return f"cmd:{self.template}"

    def settings(self) -> dict:
        return {"template": self.template, "setup_template": self.setup_template}

    def setup(self, target: Target) -> str:
        if not self.setup_template:
            return ""
        argv = cmd_argv(self.setup_template, target, None)
        return _run(argv, target.repo, self.env).stdout

    def query(self, target: Target, query: str) -> tuple[list[str], str, int]:
        argv = cmd_argv(self.template, target, query)
        result = subprocess.run(
            argv,
            cwd=target.repo,
            env=self.env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        ranked, dropped = rank(result.stdout.splitlines(), target.repo)
        return ranked, result.stdout, dropped


def make_tool(spec: str, setup_template: str | None):
    if spec == "mimry":
        return Mimry()
    if spec == "keyword":
        return Keyword()
    if spec.startswith("cmd:"):
        return Cmd(spec[len("cmd:") :], setup_template)
    raise SystemExit(f"unknown tool {spec!r}: use mimry, keyword or cmd:<template>")


def checkout(clone: Path, snapshot: str, worktree: Path) -> None:
    """A clean working tree at the snapshot, sharing the clone's
    objects."""
    if worktree.exists():
        subprocess.run(["git", "-C", str(clone), "worktree", "remove", "--force", str(worktree)])
        shutil.rmtree(worktree, ignore_errors=True)
    subprocess.run(["git", "-C", str(clone), "worktree", "prune"], check=True)
    _run(
        ["git", "-C", str(clone), "worktree", "add", "--detach", str(worktree), snapshot],
        clone,
        dict(os.environ),
    )


def remove_checkout(clone: Path, worktree: Path) -> None:
    subprocess.run(["git", "-C", str(clone), "worktree", "remove", "--force", str(worktree)])
    shutil.rmtree(worktree, ignore_errors=True)
    subprocess.run(["git", "-C", str(clone), "worktree", "prune"], check=True)


def run_repo(tool, name: str, pinned: dict, tasks: list[dict], clones: Path, work: Path) -> dict:
    language, snapshot = pinned["language"], pinned["snapshot"]
    clone = ensure_clone(clones, name)
    worktree = work / slug(name)
    scratch = work / f"{slug(name)}.out"
    checkout(clone, snapshot, worktree)
    scratch.mkdir(parents=True, exist_ok=True)
    try:
        target = Target(worktree, scratch, language)
        started = time.perf_counter()
        setup_output = tool.setup(target)
        setup_seconds = time.perf_counter() - started
        records = []
        for task in tasks:
            started = time.perf_counter()
            ranked, stdout, dropped = tool.query(target, task["query"])
            latency_ms = (time.perf_counter() - started) * 1000
            records.append(
                {
                    "repo": task["repo"],
                    "sha": task["sha"],
                    "query": task["query"],
                    "gold": task["gold"],
                    "ranked": ranked,
                    "dropped": dropped,
                    "latency_ms": round(latency_ms, 3),
                    "output_chars": len(stdout),
                    "output_tokens": len(stdout) // 4,
                    "stdout": stdout,
                }
            )
            print(f"  {name} {task['sha'][:8]} {latency_ms:8.1f} ms  top1={ranked[:1]}")
    finally:
        remove_checkout(clone, worktree)
        shutil.rmtree(scratch, ignore_errors=True)
    return {
        "repo": name,
        "language": language,
        "snapshot": snapshot,
        "setup_seconds": round(setup_seconds, 3),
        "setup_output_chars": len(setup_output),
        "tasks": records,
    }


def pinned_repos(spec: dict) -> dict[str, dict]:
    """Language and snapshot for every primary and backup repo, by
    name."""
    pinned: dict[str, dict] = {}
    for entry in spec["repos"]:
        for item in [entry, *entry.get("backups", [])]:
            pinned[item["name"]] = {"language": item["language"], "snapshot": item["snapshot"]}
    return pinned


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--tool", required=True, help="mimry, keyword or cmd:<template>")
    parser.add_argument("--setup-cmd", help="cmd: template run once per repository")
    parser.add_argument("--repos", nargs="*", help="repository names (default: all in the tasks)")
    parser.add_argument("--limit", type=int, help="first N tasks per repository")
    parser.add_argument("--out", type=Path, required=True, help="results folder for this tool")
    parser.add_argument(
        "--clones",
        type=Path,
        default=Path(tempfile.gettempdir()) / "benchrepos",
        help="where the clones live (see make_tasks.py)",
    )
    parser.add_argument("--tasks", type=Path, default=HERE / "tasks.jsonl")
    parser.add_argument("--repos-file", type=Path, default=HERE / "repos.json")
    parser.add_argument("--manifest", type=Path, default=HERE / "tasks.manifest.json")
    args = parser.parse_args(argv)

    # The frozen tasks must be the ones the manifest hashed.
    digest = hashlib.sha256(args.tasks.read_bytes()).hexdigest()
    frozen = json.loads(args.manifest.read_text(encoding="utf-8"))["tasks_sha256"]
    if digest != frozen:
        raise SystemExit(f"{args.tasks} does not match {args.manifest}")
    spec = json.loads(args.repos_file.read_text(encoding="utf-8"))
    pinned = pinned_repos(spec)
    by_repo: dict[str, list[dict]] = defaultdict(list)
    for line in args.tasks.read_text(encoding="utf-8").splitlines():
        if line.strip():
            task = json.loads(line)
            by_repo[task["repo"]].append(task)
    names = args.repos or list(by_repo)
    for name in names:
        if name not in by_repo:
            raise SystemExit(f"{name} has no tasks in {args.tasks}")

    tool = make_tool(args.tool, args.setup_cmd)
    args.out.mkdir(parents=True, exist_ok=True)
    work = args.clones / ".work" / tool.name
    work.mkdir(parents=True, exist_ok=True)
    env = {
        "tool": tool.name,
        "tool_version": tool.version(),
        "settings": tool.settings(),
        "os": platform.platform(),
        "cpu": platform.processor() or platform.machine(),
        "python": platform.python_version(),
        "date": date.today().isoformat(),
    }
    (args.out / "env.json").write_text(json.dumps(env, indent=2) + "\n", encoding="utf-8")

    for name in names:
        tasks = by_repo[name][: args.limit] if args.limit else by_repo[name]
        print(f"{name}: {len(tasks)} tasks")
        result = run_repo(tool, name, pinned[name], tasks, args.clones, work)
        result["tool"] = tool.name
        (args.out / f"{slug(name)}.json").write_text(
            json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
    shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
