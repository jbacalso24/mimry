"""Measure real coding agents finding the files a change touches, with
and without MIMRY.

Each run gives Claude Code or Codex one task from the token benchmark
(a real pull request's title, at the commit before it merged) and asks
for the source files the change must modify, without editing anything.
The answer is scored against the files the pull request changed.

Up to four setups per agent, kept apart from the operator's own agent
config, instructions, hooks and plugins:

- base: the agent as installed, with nothing added
- mimry: the same, plus MIMRY set up the way the README tells users
  to: `mimry install --project --platform <agent> --always-on --hooks`
  registers mimry-mcp and adds the skill, the always-on rules and the
  reminder hook, then `mimry init` and `mimry index` build the index
  before the run, as an existing user would have it
- cli: like mimry, without the MCP server (`--no-mcp`), so the agent
  runs the `mimry` command
- noprompt: like mimry, without the prompt hook (`--no-prompt-hook`),
  which names the top files on each submitted task

Every run gets a fresh git worktree, and the agent config that the
upstream repository ships (.claude, .codex, .mcp.json) is removed
first, so no third-party hook or MCP server runs. Claude Code may only
use read-only tools; Codex runs in its read-only sandbox.

Auth uses the operator's subscriptions, set up once by the operator:

- Claude Code: be signed in (`claude auth status`). The run uses that
  login and loads only the project's settings, instructions and MCP
  servers. With CLAUDE_CODE_OAUTH_TOKEN exported it uses that instead,
  with a sandboxed home
- Codex: run `codex login` with CODEX_HOME set to each Codex home
  that `--check` prints

Run from the repo root, so the project's mimry-mcp is first on PATH:

    uv run python benchmarks/agents/run.py --work <scratch> --check
    uv run python benchmarks/agents/run.py --work <scratch> \\
        --set dev --limit 4

Each finished run is appended to <work>/runs.<set>.jsonl, so an
interrupted run resumes where it stopped. The summary goes to
results.<set>.json next to this file, unless --only or --limit selects
a subset.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
TASKS = HERE.parent / "tokens"
AGENTS = ("claude", "codex")
# What each setup passes to `mimry install`; base installs nothing.
SETUPS = {
    "base": None,
    "mimry": ["--hooks"],
    "cli": ["--hooks", "--no-mcp"],
    "noprompt": ["--hooks", "--no-prompt-hook"],
}
ARMS = tuple(SETUPS)
MAX_FILES = 5
PROMPT = f"""Task: {{task}}

Find the source files in this repository that must be modified to complete this task.
Do not modify any files.
End your reply with a JSON array of at most {MAX_FILES} repository-relative paths, \
most likely first, and put nothing after it."""
PLATFORM = {"claude": "claude-code", "codex": "codex"}
UPSTREAM_AGENT_CONFIG = (".claude", ".codex", ".mcp.json")
CLAUDE_TOOLS = [
    "Read",
    "Grep",
    "Glob",
    "Skill",
    "Agent",
    "mcp__mimry",
    *(
        f"Bash({prefix}:*)"
        for prefix in (
            "mimry",
            "git grep",
            "git log",
            "git show",
            "git ls-files",
            "rg",
            "ls",
            "find",
            "cat",
            "head",
            "tail",
            "sed -n",
            "wc",
        )
    ),
]
# Variables an agent CLI needs to start; everything else, including the
# operator's own agent and MIMRY settings, stays out of the sandbox.
ENV_ALLOWLIST = (
    "PATH",
    "PATHEXT",
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "COMSPEC",
    "TEMP",
    "TMP",
    "TMPDIR",
    "PROGRAMDATA",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "COMMONPROGRAMFILES",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
    "OS",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "NODE_EXTRA_CA_CERTS",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "CLAUDE_CODE_GIT_BASH_PATH",
)


def git(args: list[str], cwd: Path) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True, encoding="utf-8"
    ).stdout


def agent_env(work: Path, agent: str, arm: str) -> dict[str, str]:
    """A fail-closed environment with every home in the sandbox."""
    home = work / "homes" / f"{agent}-{arm}"
    env = {name: os.environ[name] for name in ENV_ALLOWLIST if os.environ.get(name)}
    dirs = {
        "HOME": home,
        "USERPROFILE": home,
        "APPDATA": home / "AppData" / "Roaming",
        "LOCALAPPDATA": home / "AppData" / "Local",
        "XDG_CONFIG_HOME": home / ".config",
        "XDG_CACHE_HOME": home / ".cache",
        "XDG_DATA_HOME": home / ".local" / "share",
        "CLAUDE_CONFIG_DIR": home / ".claude",
        "CODEX_HOME": home / ".codex",
        "FASTMCP_HOME": home / ".fastmcp",
        "MIMRY_CACHE_HOME": home / ".mimry-cache",
    }
    for path in dirs.values():
        path.mkdir(parents=True, exist_ok=True)
    env |= {name: str(path) for name, path in dirs.items()}
    env |= {"HOMEDRIVE": home.drive, "HOMEPATH": str(home)[len(home.drive) :]}
    env |= {"NO_COLOR": "1", "PYTHONIOENCODING": "utf-8"}
    env["MIMRY_NO_GLOBAL_GITIGNORE"] = "1"
    if agent == "claude" and os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        env["CLAUDE_CODE_OAUTH_TOKEN"] = os.environ["CLAUDE_CODE_OAUTH_TOKEN"]
    return env


def claude_env(env: dict[str, str]) -> dict[str, str]:
    """The sandbox, with the operator's home only when their login is
    needed. MIMRY's cache stays in the sandbox either way."""
    if "CLAUDE_CODE_OAUTH_TOKEN" in env:
        return env
    env = {name: value for name, value in env.items() if name != "CLAUDE_CONFIG_DIR"}
    for name in ("HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA"):
        env.pop(name, None)
        if os.environ.get(name):
            env[name] = os.environ[name]
    return env


def signed_in(work: Path) -> bool:
    done = subprocess.run(
        [shutil.which("claude"), "auth", "status"],
        env=claude_env(agent_env(work, "claude", "base")),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    try:
        return bool(json.loads(done.stdout).get("loggedIn"))
    except (json.JSONDecodeError, AttributeError):
        return False


def check(work: Path, agents: list[str], arms: list[str]) -> list[str]:
    """What the operator still has to set up before runs can start."""
    missing = [f"unknown setup: {arm}" for arm in arms if arm not in SETUPS]
    # Agents read instruction files from every parent folder, so one
    # above the scratch directory would reach the runs.
    for parent in (work, *work.parents):
        for name in ("AGENTS.md", "CLAUDE.md", "CLAUDE.local.md"):
            if (parent / name).exists():
                missing.append(f"{parent / name} would reach every run; move --work elsewhere")
    for agent in agents:
        if not shutil.which(agent):
            missing.append(f"{agent} is not on PATH")
    if "claude" in agents and shutil.which("claude") and not signed_in(work):
        missing.append("Sign in to Claude Code with `claude auth login`")
    if "codex" in agents:
        for arm in arms:
            codex_home = Path(agent_env(work, "codex", arm)["CODEX_HOME"])
            if not (codex_home / "auth.json").is_file():
                missing.append(
                    f'Log Codex in for the {arm} setup: CODEX_HOME="{codex_home}" codex login'
                )
    if not shutil.which("mimry-mcp"):
        missing.append("mimry-mcp is not on PATH; run this script with `uv run`")
    return missing


def worktree(work: Path, task: dict, name: str) -> Path:
    clone = work / "repos" / task["repo"].replace("/", "__")
    if not clone.exists():
        clone.parent.mkdir(parents=True, exist_ok=True)
        git(["clone", "-q", f"https://github.com/{task['repo']}.git", str(clone)], work)
    path = work / "runs" / name
    if path.exists():
        git(["worktree", "remove", "--force", str(path)], clone)
    git(["worktree", "prune"], clone)
    git(["worktree", "add", "-q", "--detach", str(path), task["base"]], clone)
    for rel in UPSTREAM_AGENT_CONFIG:
        target = path / rel
        if target.is_dir():
            shutil.rmtree(target)
        elif target.exists():
            target.unlink()
    return path


def remove_worktree(work: Path, task: dict, path: Path) -> None:
    clone = work / "repos" / task["repo"].replace("/", "__")
    git(["worktree", "remove", "--force", str(path)], clone)


def set_up_mimry(repo: Path, agent: str, arm: str, env: dict[str, str]) -> float:
    started = time.monotonic()
    mimry = [sys.executable, "-m", "mimry.cli"]
    for args in (
        ["install", "--project", "--platform", PLATFORM[agent], "--always-on", *SETUPS[arm]],
        ["--root", str(repo), "init"],
        ["--root", str(repo), "index"],
    ):
        done = subprocess.run(
            [*mimry, *args], cwd=repo, env=env, capture_output=True, text=True, timeout=900
        )
        if done.returncode:
            raise RuntimeError(f"mimry {' '.join(args)} failed: {done.stderr or done.stdout}")
    return round(time.monotonic() - started, 1)


def registered_mcp(env: dict[str, str]) -> dict:
    """The MCP servers `mimry install` registered. It writes them to
    the sandboxed home, which a run on the operator's login skips."""
    config = Path(env["CLAUDE_CONFIG_DIR"]) / ".claude.json"
    if not config.is_file():
        return {}
    return json.loads(config.read_text(encoding="utf-8")).get("mcpServers", {})


def run_claude(repo: Path, prompt: str, env: dict[str, str], args) -> dict:
    command = [
        shutil.which("claude"),
        "-p",
        "--model",
        args.claude_model,
        "--output-format",
        "stream-json",
        "--verbose",
        "--max-turns",
        str(args.max_turns),
        "--max-budget-usd",
        str(args.max_usd),
        "--no-session-persistence",
        "--setting-sources",
        "project,local",
        "--settings",
        json.dumps(
            {
                "autoMemoryEnabled": False,
                "claudeMdExcludes": [(Path.home() / ".claude").as_posix() + "/**"],
            }
        ),
        "--strict-mcp-config",
        "--mcp-config",
        json.dumps({"mcpServers": registered_mcp(env)}),
        "--allowedTools",
        *CLAUDE_TOOLS,
    ]
    events = stream(command, prompt, repo, claude_env(env), args.timeout)
    return parse_claude(events)


def parse_claude(events: list[dict]) -> dict:
    tools: dict[str, int] = {}
    init = next((e for e in events if e.get("subtype") == "init"), {})
    for event in events:
        if event.get("type") != "assistant":
            continue
        for block in event.get("message", {}).get("content", []):
            if block.get("type") == "tool_use":
                name = block["name"]
                if name == "Bash" and block.get("input", {}).get("command", "").startswith(
                    "mimry"
                ):
                    name = "cli:mimry"
                tools[name] = tools.get(name, 0) + 1
    result = next((e for e in reversed(events) if e.get("type") == "result"), {})
    usage = {"input": 0, "cache_read": 0, "cache_write": 0, "output": 0}
    for model in result.get("modelUsage", {}).values():
        usage["input"] += model.get("inputTokens", 0)
        usage["cache_read"] += model.get("cacheReadInputTokens", 0)
        usage["cache_write"] += model.get("cacheCreationInputTokens", 0)
        usage["output"] += model.get("outputTokens", 0)
    return {
        "answer_text": result.get("result", ""),
        "error": (
            (result.get("result") or result.get("subtype")) if result.get("is_error") else None
        )
        or _stream_error(events)
        or (None if result else "no result"),
        "turns": result.get("num_turns"),
        "cost_usd": result.get("total_cost_usd"),
        "tokens": usage,
        "tools": tools,
        "mcp_servers": {s.get("name"): s.get("status") for s in init.get("mcp_servers", [])},
        "mimry_tools_at_start": sum(
            1 for t in init.get("tools", []) if t.startswith("mcp__mimry")
        ),
    }


def run_codex(repo: Path, prompt: str, env: dict[str, str], args) -> dict:
    command = [
        shutil.which("codex"),
        "exec",
        "--json",
        "--ephemeral",
        "--skip-git-repo-check",
        "--sandbox",
        "read-only",
        "--cd",
        str(repo),
        "--model",
        args.codex_model,
        "--dangerously-bypass-hook-trust",
        "--config",
        f"model_reasoning_effort={args.codex_effort}",
        "-",
    ]
    events = stream(command, prompt, repo, env, args.timeout)
    return parse_codex(events)


def parse_codex(events: list[dict]) -> dict:
    tools: dict[str, int] = {}
    answer, error, turns = "", None, 0
    usage = {"input": 0, "cache_read": 0, "cache_write": 0, "output": 0}
    for event in events:
        kind = event.get("type")
        item = event.get("item", {})
        if kind == "item.completed":
            if item.get("type") == "agent_message":
                answer = item.get("text", "")
            elif item.get("type") == "mcp_tool_call":
                name = f"mcp__{item.get('server')}__{item.get('tool')}"
                tools[name] = tools.get(name, 0) + 1
            elif item.get("type") == "command_execution":
                name = "cli:mimry" if "mimry " in item.get("command", "") else "command_execution"
                tools[name] = tools.get(name, 0) + 1
            elif item.get("type") in ("web_search", "file_change"):
                tools[item["type"]] = tools.get(item["type"], 0) + 1
        elif kind == "turn.completed":
            turns += 1
            spent = event.get("usage", {})
            cached = spent.get("cached_input_tokens", 0)
            usage["input"] += spent.get("input_tokens", 0) - cached
            usage["cache_read"] += cached
            usage["output"] += spent.get("output_tokens", 0)
        elif kind == "turn.failed":
            error = json.dumps(event.get("error") or event)[:500]
    error = error or _stream_error(events)
    return {
        "answer_text": answer,
        "error": error,
        "turns": turns,
        "cost_usd": None,
        "tokens": usage,
        "tools": tools,
        "mcp_servers": None,
        "mimry_tools_at_start": None,
    }


def _stream_error(events: list[dict]) -> str | None:
    """The error recorded for a run that crashed or timed out."""
    return next(
        (e["message"] for e in events if e.get("type") == "error" and "message" in e), None
    )


def stream(command: list, prompt: str, cwd: Path, env: dict[str, str], timeout: int) -> list[dict]:
    try:
        done = subprocess.run(
            command,
            input=prompt,
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        out = (
            exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else exc.stdout
        )
        return [
            *_json_lines(out or ""),
            {"type": "error", "message": f"timed out after {timeout}s"},
        ]
    events = _json_lines(done.stdout)
    if done.returncode and not any(e.get("type") == "result" for e in events):
        events.append({"type": "error", "message": (done.stderr or "")[-500:]})
    return events


def _json_lines(text: str) -> list[dict]:
    events = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return events


def parse_answer(text: str) -> list[str]:
    """The last JSON array of strings in the reply, normalized."""
    for match in reversed(re.findall(r"\[[^\[\]]*\]", text or "")):
        try:
            paths = json.loads(match)
        except json.JSONDecodeError:
            continue
        if isinstance(paths, list) and all(isinstance(p, str) for p in paths):
            return [re.sub(r"^\./", "", p.replace("\\", "/")).strip() for p in paths][:MAX_FILES]
    return []


def score(answer: list[str], gold: list[str]) -> dict:
    found = [path for path in gold if path in answer]
    return {
        "found": found,
        "located": len(found) == len(gold),
        "recall": round(len(found) / len(gold), 3),
        "precision": round(len(found) / len(answer), 3) if answer else 0.0,
    }


def summarize(runs: list[dict]) -> dict:
    summary = {}
    for agent in AGENTS:
        for arm in ARMS:
            rows = [r for r in runs if r["agent"] == agent and r["arm"] == arm]
            if not rows:
                continue
            totals = [sum(r["tokens"].values()) for r in rows]
            costs = [r["cost_usd"] for r in rows if r["cost_usd"] is not None]
            summary[f"{agent}/{arm}"] = {
                "runs": len(rows),
                "errors": sum(1 for r in rows if r["error"]),
                "located": sum(1 for r in rows if r["located"]),
                "mean_recall": round(statistics.mean(r["recall"] for r in rows), 3),
                "median_tokens": statistics.median(totals),
                "total_tokens": sum(totals),
                "median_seconds": statistics.median(r["seconds"] for r in rows),
                "runs_using_mimry": sum(
                    1
                    for r in rows
                    if any(t.startswith(("mcp__mimry", "cli:mimry")) for t in r["tools"])
                ),
                "cost_usd": round(sum(costs), 4) if costs else None,
            }
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--work", type=Path, required=True, help="Scratch directory")
    parser.add_argument("--set", default="dev", choices=["dev", "holdout2"])
    parser.add_argument("--agents", default="claude,codex", help="Comma-separated: claude,codex")
    parser.add_argument("--arms", default="base,mimry", help="Comma-separated: " + ",".join(ARMS))
    parser.add_argument("--only", help="Run only task ids containing this text")
    parser.add_argument("--limit", type=int, help="Run only the first N tasks")
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--claude-model", default="haiku")
    parser.add_argument("--codex-model", default="gpt-6-sol")
    parser.add_argument("--codex-effort", default="medium")
    parser.add_argument("--max-turns", type=int, default=40)
    parser.add_argument("--max-usd", type=float, default=0.5, help="Cost cap per Claude run")
    parser.add_argument("--timeout", type=int, default=900, help="Seconds per run")
    parser.add_argument("--check", action="store_true", help="Only report missing setup")
    args = parser.parse_args()
    work = args.work.resolve()
    work.mkdir(parents=True, exist_ok=True)
    agents = [a for a in args.agents.split(",") if a]
    arms = [a for a in args.arms.split(",") if a]

    missing = check(work, agents, arms)
    if missing or args.check:
        for item in missing:
            print(f"- {item}", file=sys.stderr)
        print("Ready." if not missing else "Not ready.", file=sys.stderr)
        return 1 if missing else 0

    tasks = json.loads((TASKS / f"tasks.{args.set}.json").read_text(encoding="utf-8"))
    if args.only:
        tasks = [t for t in tasks if args.only in t["id"]]
    tasks = tasks[: args.limit] if args.limit else tasks
    log = work / f"runs.{args.set}.jsonl"
    done = {}
    if log.exists():
        for line in log.read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            done[(row["id"], row["agent"], row["arm"], row["repeat"])] = row
    runner = {"claude": run_claude, "codex": run_codex}

    for task in tasks:
        for repeat in range(args.repeats):
            for agent in agents:
                for arm in arms:
                    key = (task["id"], agent, arm, repeat)
                    if key in done:
                        continue
                    name = f"{task['id'].replace('/', '__').replace('#', '-')}-{agent}-{arm}"
                    repo = worktree(work, task, name)
                    env = agent_env(work, agent, arm)
                    setup_seconds = set_up_mimry(repo, agent, arm, env) if SETUPS[arm] else None
                    started = time.monotonic()
                    outcome = runner[agent](repo, PROMPT.format(task=task["task"]), env, args)
                    seconds = round(time.monotonic() - started, 1)
                    answer = parse_answer(outcome.pop("answer_text"))
                    row = {
                        "id": task["id"],
                        "agent": agent,
                        "arm": arm,
                        "repeat": repeat,
                        "model": args.claude_model if agent == "claude" else args.codex_model,
                        "gold": task["gold"],
                        "answer": answer,
                        **score(answer, task["gold"]),
                        **outcome,
                        "seconds": seconds,
                        "mimry_setup_seconds": setup_seconds,
                    }
                    with log.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps(row) + "\n")
                    done[key] = row
                    remove_worktree(work, task, repo)
                    print(
                        f"{task['id']:<28} {agent:<6} {arm:<5}"
                        f" {'ok' if row['located'] else '--'} recall {row['recall']:.2f}"
                        f" tokens {sum(row['tokens'].values()):>8} {seconds:>6}s"
                        f"{'  ERROR ' + str(row['error']) if row['error'] else ''}",
                        file=sys.stderr,
                    )

    selected = {t["id"] for t in tasks}
    runs = [r for r in done.values() if r["id"] in selected]
    report = {"summary": summarize(runs), "runs": runs}
    if not args.only and not args.limit:
        (HERE / f"results.{args.set}.json").write_text(
            json.dumps(report, indent=2) + "\n", encoding="utf-8"
        )
    print(json.dumps(report["summary"], indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
