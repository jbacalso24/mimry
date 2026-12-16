# Repo-task benchmark protocol

This file is the pre-registration.
It is committed together with `repos.json`, `tasks.jsonl` and `tasks.manifest.json`, and that commit comes before any code-search tool is run on these tasks.
The tasks' sha256 is recorded in `tasks.manifest.json`, so anyone can check that the tasks were not edited after the freeze.

## Question

Given a real change request, does a tool point an agent at the files that were actually changed, and at what cost?
The benchmark does not measure whether an agent can write the fix.

## Tasks

A task is one commit on the default branch of a pinned repository.
Its query is the commit subject, cleaned as described below.
Its gold is the set of source files the commit changed.

The task generator is `make_tasks.py`.
It reads no clock and no random numbers, so the same clones always give the same bytes.

## Repositories

`repos.json` lists the repositories and the snapshot commit of each.
The primary repositories are:

- psf/black (Python)
- honojs/hono (TypeScript)
- junegunn/fzf (Go)
- google/gson (Java)
- serilog/serilog (C#)
- sharkdp/bat (Rust)

Each primary has an ordered list of backups in the same language.
A backup replaces its primary only when the primary yields fewer than 15 tasks, and the first backup that yields 15 or more is used.
The manifest names the repository actually used for each primary, and the results report it.

## Snapshot

The snapshot of a repository is the last commit on its default branch dated before 2026-03-01.
It is resolved with `git rev-list -1 --before=2026-03-01 origin/HEAD` on a full-history clone.
The generator re-resolves each snapshot and stops if it differs from `repos.json`.
The window is the commits after the snapshot up to and including 2026-09-30, by committer date, first-parent, no merges.

## Filters

A commit is kept when all of these hold, checked in this order:

1. It changes 1 to 3 source files.
   A source file has a code extension for its language (`.py`; `.ts` and `.tsx` but not `.d.ts`; `.go`; `.java`; `.cs`; `.rs`).
   It is not in a test, docs or generated location, and it is not CI config.
   Tests are files under a `test`, `tests`, `__tests__`, `spec`, `specs`, `testdata`, `testing` or `fixtures` directory, a directory ending in `.test` or `.tests`, or a file named like `*_test.go`, `*.test.ts`, `*.spec.ts`, `test_*.py`, `*Test.java` or `*Tests.cs`.
   Docs are under a `docs` or `doc` directory.
   Generated files are under a `generated` directory or named like `*.pb.go`, `*_generated.*`, `*.designer.cs` or `*.g.cs`.
   CI config is under `.github` or `.circleci`.
   Lockfiles and other non-code files fall outside the extension rule.
2. Every one of those source files exists at the snapshot.
   A file the commit adds does not exist at the snapshot, so the commit is dropped.
3. Its subject, after removing `(#123)`, `#123`, bracketed tags and a conventional-commit prefix such as `fix(x):`, has at least 4 words.
   A word is a whitespace-separated token with a letter or digit.
4. Its subject does not start with, and does not consist only of, one of these words: bump, release, version, changelog, merge, revert, typo, lint, format, chore, docs, deps, ci.
   The check reads the type of a conventional commit as the first word, so `chore(deps): ...` is dropped.

The gold is the kept source files, sorted.
Test and doc files a commit also changed are not in the gold.

The earliest kept tasks are taken first, up to 50 per repository.
There is no random sampling.

## Tools

A tool gets the query and the checkout at the snapshot, and returns a ranked list of repository files.
Every tool is run on a clean checkout of the same snapshot, with `git worktree`.
The ranked list is the top 10, repository-relative, forward slashes, de-duplicated, in the order the tool gave.
The same existence filter applies to every tool, and every dropped line is counted.
A command's exit status is not used: its stdout is its answer.

- `mimry` runs `mimry init`, then `mimry index`, timed as setup, then `mimry find --limit 10 -- <query>` per task.
- `keyword` is a pure-Python keyword baseline with no external binary.
  It splits the query into words of 3 or more characters, drops common English stopwords, and counts each remaining word with a case-insensitive whole-word match in every source file of the repository's language.
  Source files are found by walking the checkout, skipping hidden folders such as `.git`.
  Files are ranked by the number of distinct words they contain, then by total count, then by path.
  Its stdout is one line per word and file match: word, path and count, tab-separated.
  It has no setup step.
- `cmd:<template>` runs any external tool.
  The template is split into argv items with shell-style splitting before any substitution, so `{query}` is always one argument and never goes through a shell.
  `{repo}` is the checkout path and `{out}` is a per-repository output folder.
  An optional `--setup-cmd` template runs once per repository and is timed as setup.
  The command prints ranked paths, one per line, best first.
  A line that is not an existing file inside the repository is dropped, and the drop is counted.

## Metrics

Hit@k is 1 when any gold file is in the top k, else 0.
Recall@k is the share of gold files in the top k.
MRR is 1 divided by the rank of the first gold file in the top 10, or 0 when there is none, so MRR is cut at 10.
Latency is the wall-clock time of the query step in milliseconds, reported as median and p95 (nearest rank).
Answer tokens are the characters of the raw stdout divided by 4, rounded down, which is an estimate and not a tokenizer count.
Setup time is the wall-clock time of the setup step in seconds.

## Statistics

Every 95% interval is a percentile bootstrap with 10,000 resamples and seed 20261216.
Per repository, the bootstrap resamples tasks.
For the macro average, each repository's value is computed, the average is taken over repositories, and the bootstrap resamples tasks within each repository.
Every tool is scored on the same tasks: the tasks present for every tool given to `score.py`.
For each pair of tools, the comparison uses the tasks both ran.
It reports the wins, losses and ties on Hit@5, an exact two-sided McNemar p-value on the discordant pairs, and a paired bootstrap interval for the difference in Hit@5 and in MRR.
No correction for multiple comparisons is applied, and the summary says so.

## Reporting

Results are reported once and as they come out.
A full run is reported in full, including a repository with few tasks and a backup that was used.
A change to a metric, a filter or a tool after results exist is an amendment: it is written down with the date and the result it follows, and both versions are reported.
The benchmark is not used to choose among settings.

## Holdout

These tasks are a holdout.
MIMRY development must never use them: not to tune the ranker, the stopwords, the query handling or any setting, and not to pick a tool version by its score here.
The repository tasks are a separate test set from the existing localization and token benchmarks, which are not changed by this work.

## Adding a tool

A new tool is plugged in with `--tool "cmd:<template>"` and needs no change to the protocol or to the tasks.
Its results go under `results/<name>/`, and `score.py` takes every such folder at once.
A new tool is scored on the same tasks as the others, so the same freeze applies to it.

## Amendment 1 (2026-12-16, before any comparative run)

This amendment is written before any comparative run, and it changes the freeze in three ways.
It also records what happened before it.

1. C# backups.
   serilog/serilog yields 1 task, below the 15-task minimum.
   Its C# backups are tried in this order, and the first one with at least 15 tasks replaces it: App-vNext/Polly, FluentValidation/FluentValidation, AutoMapper/AutoMapper, jbogard/MediatR.
   Their snapshots are in `repos.json`.
   They yield 5, 7, 0 and 0 tasks, so none reaches 15, and serilog/serilog stays at 1 task and is reported below the minimum.
   The manifest now records the backups tried for each primary.
   Because no backup qualified, `tasks.jsonl` is unchanged, and its sha256 is still `4563d1f6ebbcc09498ca4e098139d387b8d850b91774b0f59e7dea11df87d4a0`.
2. Baseline rename.
   The `rg` baseline is replaced by `keyword`, a pure-Python baseline with the same algorithm: words of 3 or more characters minus stopwords, a case-insensitive whole-word match per source file, ranked by distinct words matched and then total count, with ties by path.
   The reason is that `rg` is an external binary, which was not installed on the machine that ran the smoke test, and a pure-Python baseline lets anyone run it.
   No results were produced under the name `rg`.
3. Smoke run disclosure.
   Before this amendment, `mimry` ran on the first 5 psf/black tasks as a smoke test, after commit 026666e and before the freeze was final.
   Those 5 tasks stay in the set.
   The smoke numbers are not results, and nothing was compared with them.
   The `rg` smoke attempt failed because no binary was installed.
   The smoke runs after this amendment repeat the 5 psf/black tasks for `mimry` and `keyword`, and they are still smoke only.
