"""Score tools on the repo tasks: per repository, macro average and
pairs.

    uv run python benchmarks/repotasks/score.py
    benchmarks/repotasks/results/mimry \
        benchmarks/repotasks/results/keyword

Every folder holds the output of run.py for one tool. All tools are
scored on the tasks every one of them ran, so the rows are comparable.
PROTOCOL.md states the metrics and the statistics.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import statistics
from itertools import combinations
from pathlib import Path

HERE = Path(__file__).resolve().parent
RESAMPLES = 10_000
SEED = 20261216
RATE_COLUMNS = ["Hit@1", "Hit@5", "Hit@10", "Recall@5", "Recall@10", "MRR"]
LATENCY_COLUMNS = ["Latency median (ms)", "Latency p95 (ms)", "Answer tokens median"]
COLUMNS = [*RATE_COLUMNS, *LATENCY_COLUMNS]


def task_metrics(record: dict) -> dict[str, float]:
    gold = set(record["gold"])
    ranked = record["ranked"]
    first = next((rank for rank, path in enumerate(ranked, 1) if path in gold), None)
    return {
        "Hit@1": float(first is not None and first <= 1),
        "Hit@5": float(first is not None and first <= 5),
        "Hit@10": float(first is not None),
        "Recall@5": len(gold & set(ranked[:5])) / len(gold),
        "Recall@10": len(gold & set(ranked[:10])) / len(gold),
        "MRR": 1 / first if first else 0.0,
        "latency": record["latency_ms"],
        "tokens": record["output_tokens"],
    }


def p95(values: list[float]) -> float:
    ordered = sorted(values)
    return ordered[max(0, math.ceil(0.95 * len(ordered)) - 1)]


def column_value(column: str, values: list[float]) -> float:
    if column == "Latency p95 (ms)":
        return p95(values)
    if column in ("Latency median (ms)", "Answer tokens median"):
        return statistics.median(values)
    return statistics.fmean(values)


def _interval(stats: list[float]) -> tuple[float, float]:
    stats.sort()
    low = stats[int(0.025 * len(stats))]
    high = stats[math.ceil(0.975 * len(stats)) - 1]
    return low, high


def bootstrap(values: list, stat) -> tuple[float, float]:
    """Percentile interval over tasks; a fresh seeded generator per
    call."""
    rng = random.Random(SEED)
    stats = [stat(rng.choices(values, k=len(values))) for _ in range(RESAMPLES)]
    return _interval(stats)


def macro_bootstrap(groups: list[list[float]], column: str) -> tuple[float, float]:
    """Resample tasks inside each repository, then average the
    repositories."""
    rng = random.Random(SEED)
    stats = []
    for _ in range(RESAMPLES):
        per_repo = [column_value(column, rng.choices(group, k=len(group))) for group in groups]
        stats.append(statistics.fmean(per_repo))
    return _interval(stats)


def mcnemar_exact(wins: int, losses: int) -> float:
    """Two-sided exact McNemar p-value on the discordant pairs."""
    n = wins + losses
    if n == 0:
        return 1.0
    low = min(wins, losses)
    tail = sum(math.comb(n, i) for i in range(low + 1)) / 2**n
    return min(1.0, 2 * tail)


def load_tool(folder: Path) -> dict:
    env = json.loads((folder / "env.json").read_text(encoding="utf-8"))
    repos: dict[str, dict] = {}
    for path in sorted(folder.glob("*.json")):
        if path.name == "env.json":
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        repos[data["repo"]] = data
    return {"label": folder.name, "env": env, "repos": repos}


def common_tasks(tools: list[dict]) -> set[tuple[str, str]]:
    keys = None
    for tool in tools:
        ran = {
            (task["repo"], task["sha"])
            for repo in tool["repos"].values()
            for task in repo["tasks"]
        }
        keys = ran if keys is None else keys & ran
    return keys or set()


def tool_rows(tool: dict, keys: set[tuple[str, str]]) -> dict:
    """Per-repo values with intervals, and the macro row, for one
    tool."""
    per_repo: dict[str, dict] = {}
    groups: dict[str, list[dict]] = {}
    for name in sorted(tool["repos"]):
        repo = tool["repos"][name]
        records = [task for task in repo["tasks"] if (task["repo"], task["sha"]) in keys]
        if not records:
            continue
        metrics = [task_metrics(task) for task in records]
        groups[name] = metrics
        per_repo[name] = {
            "tasks": len(records),
            "setup_seconds": repo["setup_seconds"],
            "columns": column_values(metrics, bootstrap),
        }
    macro_columns = {}
    for column in COLUMNS:
        values = [column_value(column, group_values(groups[name], column)) for name in groups]
        ci = macro_bootstrap([group_values(groups[name], column) for name in groups], column)
        macro_columns[column] = {"value": statistics.fmean(values), "ci": list(ci)}
    setups = [per_repo[name]["setup_seconds"] for name in per_repo]
    return {
        "repos": per_repo,
        "macro": {
            "columns": macro_columns,
            "setup_seconds": statistics.fmean(setups) if setups else None,
            "repos": len(per_repo),
        },
    }


def group_values(metrics: list[dict], column: str) -> list[float]:
    key = {
        "Latency median (ms)": "latency",
        "Latency p95 (ms)": "latency",
        "Answer tokens median": "tokens",
    }.get(column, column)
    return [item[key] for item in metrics]


def column_values(metrics: list[dict], boot) -> dict:
    out = {}
    for column in COLUMNS:
        values = group_values(metrics, column)
        value = column_value(column, values)
        stat = lambda sample, c=column: column_value(c, sample)  # noqa: E731
        out[column] = {"value": value, "ci": list(boot(values, stat))}
    return out


def pair_rows(tool_a: dict, tool_b: dict, keys: set[tuple[str, str]]) -> dict:
    ordered = sorted(keys)
    by_key = {}
    for tool in (tool_a, tool_b):
        for repo in tool["repos"].values():
            for task in repo["tasks"]:
                if (task["repo"], task["sha"]) in keys:
                    by_key[(tool["label"], task["repo"], task["sha"])] = task_metrics(task)
    pairs = [
        (
            by_key[(tool_a["label"], repo, sha)],
            by_key[(tool_b["label"], repo, sha)],
        )
        for repo, sha in ordered
    ]
    wins = sum(1 for a, b in pairs if a["Hit@5"] and not b["Hit@5"])
    losses = sum(1 for a, b in pairs if b["Hit@5"] and not a["Hit@5"])
    diffs = {}
    for metric in ("Hit@5", "MRR"):
        values = [a[metric] - b[metric] for a, b in pairs]
        diffs[metric] = {
            "value": statistics.fmean(values),
            "ci": list(bootstrap(values, statistics.fmean)),
        }
    return {
        "a": tool_a["label"],
        "b": tool_b["label"],
        "tasks": len(pairs),
        "hit5_wins": wins,
        "hit5_losses": losses,
        "hit5_ties": len(pairs) - wins - losses,
        "mcnemar_p": mcnemar_exact(wins, losses),
        "hit5_diff": diffs["Hit@5"],
        "mrr_diff": diffs["MRR"],
    }


def fmt(value: float, column: str) -> str:
    if "latency" in column.lower() or "tokens" in column.lower():
        return f"{value:.1f}"
    return f"{value:.3f}"


def cell(entry: dict, column: str) -> str:
    text = fmt(entry["value"], column)
    low, high = entry["ci"]
    return f"{text} [{fmt(low, column)}, {fmt(high, column)}]"


def table(tools: list[dict], rows: dict[str, dict]) -> list[str]:
    header = "| Tool | " + " | ".join(COLUMNS) + " | Setup (s) |"
    rule = "| --- |" + " ---: |" * (len(COLUMNS) + 1)
    lines = [header, rule]
    for tool in tools:
        row = rows[tool["label"]]
        cells = [cell(row["columns"][c], c) for c in COLUMNS]
        lines.append(f"| {tool['label']} | " + " | ".join(cells) + f" | {row['setup']} |")
    return lines


def render(summary: dict, tools: list[dict]) -> str:
    labels = [tool["label"] for tool in tools]
    lines = [
        "# Repo-task benchmark summary",
        "",
        f"Tools: {', '.join(labels)}.",
        f"Tasks scored: {summary['tasks']} (the tasks every tool ran).",
        "",
        "Intervals are 95% percentile bootstrap intervals over tasks, with 10,000",
        f"resamples and seed {SEED}.",
        "The macro row averages the repositories with equal weight, and its",
        "interval resamples tasks inside each repository.",
        "No correction for multiple comparisons is applied.",
        "",
    ]
    if summary.get("repos_used"):
        lines += ["Repositories used:", ""]
        lines += [f"- {item}" for item in summary["repos_used"]]
        lines.append("")
    macro_rows = {
        tool["label"]: {
            "columns": summary["tools"][tool["label"]]["macro"]["columns"],
            "setup": _setup_text(summary["tools"][tool["label"]]["macro"]["setup_seconds"]),
        }
        for tool in tools
    }
    lines += ["## Macro average over repositories", ""]
    lines += table(tools, macro_rows)
    lines.append("")
    repo_names = sorted({name for tool in summary["tools"].values() for name in tool["repos"]})
    for name in repo_names:
        counts = {t: summary["tools"][t]["repos"][name]["tasks"] for t in labels}
        lines += [f"## {name} ({counts[labels[0]]} tasks)", ""]
        rows = {
            t: {
                "columns": summary["tools"][t]["repos"][name]["columns"],
                "setup": _setup_text(summary["tools"][t]["repos"][name]["setup_seconds"]),
            }
            for t in labels
        }
        lines += table(tools, rows)
        lines.append("")
    if summary["pairs"]:
        lines += ["## Pairwise, on the same tasks", ""]
        lines.append(
            "| A | B | Tasks | Hit@5 A only | Hit@5 B only | Ties | McNemar p | "
            "Hit@5 diff A-B | MRR diff A-B |"
        )
        lines.append("| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
        for pair in summary["pairs"]:
            hit = pair["hit5_diff"]
            mrr = pair["mrr_diff"]
            lines.append(
                f"| {pair['a']} | {pair['b']} | {pair['tasks']} | {pair['hit5_wins']} | "
                f"{pair['hit5_losses']} | {pair['hit5_ties']} | {pair['mcnemar_p']:.4f} | "
                f"{cell(hit, 'Hit@5')} | {cell(mrr, 'MRR')} |"
            )
        lines.append("")
    return "\n".join(lines) + "\n"


def _setup_text(seconds: float | None) -> str:
    return "-" if seconds is None else f"{seconds:.1f}"


def summarise(tools: list[dict]) -> dict:
    keys = common_tasks(tools)
    summary: dict = {"tasks": len(keys), "tools": {}, "pairs": []}
    for tool in tools:
        summary["tools"][tool["label"]] = tool_rows(tool, keys)
    for a, b in combinations(tools, 2):
        summary["pairs"].append(pair_rows(a, b, keys))
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("folders", nargs="+", type=Path, help="one results folder per tool")
    parser.add_argument("--out", type=Path, default=HERE / "results")
    parser.add_argument("--manifest", type=Path, default=HERE / "tasks.manifest.json")
    args = parser.parse_args(argv)

    tools = [load_tool(folder) for folder in args.folders]
    summary = summarise(tools)
    if args.manifest.exists():
        manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
        summary["repos_used"] = [
            f"{name} -> {info['used']} ({info['role']}, {info['tasks']} tasks)"
            if info["used"] != name
            else f"{name} ({info['role']}, {info['tasks']} tasks)"
            for name, info in manifest["repos"].items()
        ]
    summary["env"] = {tool["label"]: tool["env"] for tool in tools}
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "summary.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    (args.out / "summary.md").write_text(render(summary, tools), encoding="utf-8")
    print((args.out / "summary.md").read_text(encoding="utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
