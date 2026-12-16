# Repo-task benchmark

This benchmark asks whether a code-search tool points an agent at the files a real change touched, and what that costs.
The tasks are commits from six pinned repositories, and [PROTOCOL.md](PROTOCOL.md) states every rule, including the one that makes the freeze checkable.
No tool was tuned on these tasks, and any tool can be plugged in.

## Reproduce

The tasks are frozen in `tasks.jsonl`, and `tasks.manifest.json` records their sha256, which `run.py` checks before it runs.
Clones go to a folder you choose, and `run.py` creates any that are missing.

    uv run python benchmarks/repotasks/run.py --tool mimry --out benchmarks/repotasks/results/mimry --clones C:/tmp/benchrepos
    uv run python benchmarks/repotasks/run.py --tool keyword --out benchmarks/repotasks/results/keyword --clones C:/tmp/benchrepos
    uv run python benchmarks/repotasks/score.py benchmarks/repotasks/results/mimry benchmarks/repotasks/results/keyword

The results and the summary land in `benchmarks/repotasks/results/`, which is ignored by git.
Use `--repos psf/black --limit 5` on `run.py` for a quick check.

## Plug in a tool

A tool is any command that prints ranked file paths, one per line, best first, for a query.
Pass it as `--tool "cmd:<template>"`, with these placeholders:

- `{query}` is the query, passed as one argument and never through a shell.
- `{repo}` is the checkout path at the snapshot, and the command runs there.
- `{out}` is a scratch folder for the tool, per repository.

For example:

    uv run python benchmarks/repotasks/run.py --tool "cmd:my-search --root {repo} --top 10 {query}" --out benchmarks/repotasks/results/my-search

Use `--setup-cmd "<template>"` for a step that runs once per repository, such as building an index; its time is reported as setup.
Lines that are not existing files in the repository are dropped, and the count of drops is stored with each task.
Use forward slashes in templates, because the template is split with shell-style rules.

Then score it with the others, in one call: every tool is scored on the tasks all of them ran.

## Files

- `PROTOCOL.md` is the pre-registration: tasks, filters, snapshots, metrics, statistics and the holdout rule.
- `repos.json` pins each repository and its snapshot commit, with its backups.
- `make_tasks.py` builds `tasks.jsonl` and `tasks.manifest.json` from the clones, deterministically.
- `run.py` checks each repository out at its snapshot for one tool and stores the ranking per task.
- `score.py` writes `results/summary.md` and `results/summary.json`.
