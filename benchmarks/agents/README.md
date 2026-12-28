# Agent benchmark: real agents with and without MIMRY

The [token benchmark](../tokens/README.md) compares scripted searches.
This one runs real coding agents, Claude Code and Codex, on the same tasks, once with MIMRY set up and once without, and measures whether they find the files a change touches and what that costs.

## Method

Each run gives an agent one task and this prompt:

```
Task: <pull request title>

Find the source files in this repository that must be modified to complete this task.
Do not modify any files.
End your reply with a JSON array of at most 5 repository-relative paths, most likely first, and put nothing after it.
```

The tasks are the token benchmark's: real merged pull requests, run at the commit before they merged, with the non-test source files they modified as the gold set (see its [task selection](../tokens/README.md#task-selection)).
dev is used to build and pilot the harness; holdout2 gives the reported numbers and is run once per version, never to tune.

Each agent runs in up to four setups, picked with `--arms`:

- **base**: the agent with nothing added.
- **mimry**: the same agent with MIMRY set up as the README tells users to, `mimry install --project --platform <agent> --always-on --hooks`, which registers `mimry-mcp` and adds the skill, the always-on rules and the reminder hook.
  `mimry init` and `mimry index` run before the timed run, because an existing user already has an index.
- **cli**: like mimry, but without the MCP server (`--no-mcp`), so the agent runs the `mimry` command.
- **noprompt**: like mimry, but without the prompt hook (`--no-prompt-hook`), which names the top files on each submitted task.

Isolation:

- Every agent and setup has its own sandboxed home directory for MIMRY's install and index.
- Claude Code runs on the operator's own login, with their settings, instructions, plugins, memory and MCP servers switched off; only what is in the worktree and MIMRY's own server loads.
- The harness refuses to start when a parent of the scratch directory holds an `AGENTS.md` or `CLAUDE.md`, because agents read those too.
- Every run gets a fresh git worktree.
  Agent config shipped by the upstream repository (`.claude`, `.codex`, `.mcp.json`) is removed first, so no third-party hook or MCP server runs.
- Claude Code may only use read-only tools: Read, Grep, Glob, skills, subagents, the MIMRY MCP tools, and read-only shell commands (`git grep`, `git log`, `git show`, `git ls-files`, `rg`, `ls`, `find`, `cat`, `head`, `tail`, `sed -n`, `wc` and `mimry`).
- Codex runs in its read-only sandbox.

Recorded for each run:

- the answer, the gold files it contains, whether it contains all of them ("located"), recall and precision
- tokens: uncached input, cache reads, cache writes and output, summed over every model the run used
- Claude Code's cost estimate in dollars (Codex reports none)
- turns, wall-clock seconds, and every tool call by name, with MIMRY's MCP tools and `mimry` shell commands counted separately
- for Claude Code, each MCP server's status when the agent started and how many MIMRY tools it had at that point

Results compare the two setups of the same agent.
Token counts are not comparable between agents, because each reports usage differently.

## Running it

Both agents bill the operator's subscription.
Claude Code uses the login it already has (`claude auth status`):

```powershell
uv run python benchmarks/agents/run.py --work C:/tmp/mimry-agents --check
```

`--check` prints a `codex login` command for each Codex home; run each in the same shell.
To use a separate token instead, export `CLAUDE_CODE_OAUTH_TOKEN` from `claude setup-token`; Claude Code then gets a sandboxed home too.

Then, from the repo root, so the project's `mimry-mcp` is first on `PATH`:

```bash
uv run python benchmarks/agents/run.py --work C:/tmp/mimry-agents --set dev --limit 4
```

Options:

- `--agents claude,codex` and `--arms base,mimry,cli,noprompt` select what runs.
- `--claude-model` (default `haiku`), `--codex-model` (default `gpt-6-sol`) and `--codex-effort` (default `medium`) select the models.
- `--repeats N` runs each task N times.
- `--max-usd` (default 0.5) caps the cost of each Claude Code run.
- `--max-turns` (default 40) and `--timeout` (default 900 seconds) cap each run.

Each finished run is appended to `<work>/runs.<set>.jsonl`, and a rerun skips runs already there, so an interrupted run resumes.
A full run writes `results.<set>.json` next to this file; `--only` and `--limit` print the summary without writing it.

## Results

None yet.
