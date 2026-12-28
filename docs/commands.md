# Commands in detail

This page lists every command, then covers filters, pagination, diagnostics and plan trees.

## All commands

Add `--verbose` (`-v`) to any command for paths, scores, and raw ranking reasons.

| Command | Use it to |
|---|---|
| `mimry preflight "<task>"` | Start a task: context pack plus the files to read first (`--files a.py,b.py` names files the task already touches, and the pack shows the files around them; `--semantic` blends in local semantic chunks, building them when missing or stale; `--force-refresh` runs the full refresh first) |
| `mimry find "<query>"` | Rank files in the current indexed directory and its descendants; `--everywhere` searches the whole repository and explicit `--path-glob` overrides the default scope. Repeat `--language`, `--path-glob`, or `--exclude-glob`, and page with `--offset`/`--limit` (`--semantic` blends fuzzy matches; `--snippets` adds bounded, live-source excerpts) |
| `mimry related "<query>"` | Find files connected through the graph |
| `mimry semantic "<query>"` | Fuzzy recall for "I remember something like..." |
| `mimry symbol <name>` | Find where a symbol or Markdown heading is defined, or a file by name (`--source` prints its code, read from disk, with its direct callers; `--file` and `--line` pick one of several and need `--source`) |
| `mimry context "<task>"` | Write a context pack without the preflight checks |
| `mimry explain "<task>"` | Files, key symbols, and how they connect |
| `mimry path <a> <b>` | Shortest relationship path between two files or symbols (`--json` for tools) |
| `mimry callers <name>` | Functions that call a function, from the graph (`--depth` follows the chain up to 3 calls, `--file` picks one of several, `--line N` picks the symbol that starts on line N or spans it, `--file path:N` does the same, `--json` for tools) |
| `mimry callees <name>` | Functions that a function calls, with the same options |
| `mimry impact <name-or-path>` | What a change touches: callers by depth, the files that import it, and the tests to run (`--changed` checks the working tree against HEAD, `--base REF` checks it against the merge base of REF and HEAD, `--depth` follows up to 5 calls, `--file` and `--line` pick one of several as for `callers`, `--json` for tools) |
| `mimry outline <file>` | A file's symbols in line order, nested by line span, with their line ranges, read from the index so the file is not opened (`--json` for tools) |
| `mimry history "<query>"` | Find the commits that added, removed or renamed files matching a query (`--limit N`, `--in REF` to check a branch or tag, `--json` for tools) |
| `mimry why <file> --query "<task>"` | Why a file ranks for a query |
| `mimry route "<task>"` | Recommend an agent role (`--json` for tools) |
| `mimry brief "<task>" --agent <role>` | Write a role-specific brief |
| `mimry init` / `mimry index` | Set up a repo and build the index |
| `mimry reindex` / `mimry refresh` | Update the index ahead of time (`--full` re-parses everything); query commands index a repo that was never indexed, update a stale index, and rebuild missing graph files on their own |
| `mimry status` | Is the index current? (`--verify` re-hashes every file) |
| `mimry embed download` / `mimry embed status` | Fetch the optional embedding model once (needs `mimry[embed]`), or show whether `find` can use it; `MIMRY_EMBED=0` turns it off |
| `mimry doctor` | Read-only install, parser, index, and cache diagnostics (`--json` for tools); common problems and fixes are in [troubleshooting](troubleshooting.md) |
| `mimry watch` | Poll for changes and refresh when they settle, printing one line per refresh |
| `mimry git-hooks` | Keep the index fresh with git hooks (`install`/`uninstall`/`status`); the post-commit hook also records feedback from the commit, and re-running `mimry git-hooks` upgrades existing hooks |
| `mimry feedback ...` | Record what helped; `feedback stats`, `list`, `show <id>` read it back, and each record names the mimry version that wrote it (`null` for records written before that was stored); `feedback stats` also shows, for the last 30 days, how many preflights ran and how many commits had a preflight first, and, only when at least one commit had one, how many of those held a changed file in the preflight's top five; `--from-json FILE` reads a feedback payload from a JSON file, and `--from-commit [REV]` records a commit's changed files against the last preflight before it, when the commit touches a file that preflight suggested or its message or a changed file name shares a task word with it; the hooks also record a session's reads and edits after a find, unless `MIMRY_SESSION_FEEDBACK=0` |
| `mimry stats` | Show the tokens MIMRY saved, estimated (characters / 4): ranged Reads of files it named, and searches answered from the index, for this session and all time; the session is the Claude Code session id from `--session` or `MIMRY_SESSION_ID`; `--json` for machine output; `--statusline` reads Claude Code's status line JSON on stdin and prints one line, or nothing; with no hook record in the repo it says the repo is not tracked instead of showing 0 |
| `mimry roots` | List indexed folders on this machine (`--prune` forgets deleted ones) |
| `mimry plan ...` | Store and render explicit plan trees |
| `mimry mcp` | Run the MCP server (same as `mimry-mcp`) |
| `mimry adapters` | List the file-type adapters |
| `mimry install` / `mimry uninstall` | Manage agent skills; `mimry install --refresh` rewrites the installed ones to this version |
| `mimry digest` | Print a canonical digest of the index |
| `mimry bench` | Replay this repo's recent merged pull requests and score how well MIMRY finds the files each one changed (`--tasks N`, `--json`, `--keep`; local only, no network or model calls) |
| `mimry report` | Print the graph report, with its Suggested Questions |
| `mimry export --format {html,graphml,cypher,obsidian}` | Write the graph as an HTML viewer, GraphML, Cypher, or an Obsidian vault |
| `mimry cache wipe --current` | Delete this repo's cached index |

Use `mimry --root /path/to/repo <command>` to target another repo.

## Filtering and paging `find`

`find` applies every filter before pagination.
`--language` matches a file by its extension and by the languages of the symbols indexed in it, accepts extensions and display names as names (`py`, `ts`, `rs`, `Terraform`), counts `.tsx` files as TypeScript, and rejects names it does not know.
Path globs are case-sensitive and repository-relative.
`*` matches within one path segment, and `**` matches zero or more whole segments, so `*.py` matches only files at the root and `**/*.py` matches Python files at any depth.
The active scope is shown in CLI output, in the MCP `scope` field and in verbose ranking reasons.
Absolute or `..` globs, non-string filter values and invalid pagination values are rejected.

Pagination is opt-in: pass `--offset 0` (MCP `offset: 0`) for the first page, then raise `--offset` by `--limit` for each later page.
Without `--offset`, `find` keeps its compact ranking, which can differ from the first page of a paginated search.
MCP `scope` reports the normalized `offset` and whether pagination was requested.

## Refreshing installed skills

`mimry install --refresh` rewrites the MIMRY skills that are already installed, so they match the version you are running.
It covers every platform in your user profile and, when the current directory is inside a Git repository, that repository's project install.
For each install it rewrites the skill and its references, plus the always-on rules and hooks where those were added.
Claude Code's hooks are added to an install that lacks them, unless the install opted out with `--no-hooks`; an install made before the record kept that choice counts as not opted out.
It installs nothing else: a platform without a skill, or a missing always-on rule, stays missing.
It does not register MCP servers.
It adds `.mimry/` to Git's global ignore file only when that line is missing, so a second run writes nothing.

`mimry upgrade` runs the refresh with the new version after a successful upgrade, so usually you do not need to run it yourself.
`--refresh` cannot be combined with `--platform`, `--project`, `--status`, `--dry-run`, `--list-platforms`, `--always-on`, `--hooks`, `--no-hooks`, `--prompt-hook` or `--no-prompt-hook`.
A `--no-mcp` install stays without MCP after a refresh.

## Removing an install

`mimry uninstall --platform <name>` removes the skill, its references and its version marker.
Add `--project` to remove a project install, and `--always-on` or `--hooks` to remove its always-on rules or project hooks too.
Claude Code's user-level hooks in `~/.claude/settings.json` are removed with the install.
MIMRY removes only its own part of a file it shares with you, and says so: `Removed MIMRY's hooks from .claude/settings.json` means the file stays with your settings.
A file is deleted only when MIMRY created it and nothing else is left in it, and a folder is removed only when MIMRY created it and it is empty.
Git's global ignore file is shared by every install on the machine, so uninstall leaves MIMRY's lines there and prints how to remove them.
Pass `--git-ignore` to remove them: MIMRY's `# MIMRY` line and the `.mimry/` line after it go, and every other line stays as it was.

## Diagnosing an install with `doctor`

`mimry doctor` checks that the installed code matches its package, that its dependencies and parsers work, that the repo's index and caches are intact, and that Git's global ignore file lists `.mimry/`.
A missing `.mimry/` line there is a warning that does not change the exit code, because a repo can be ignored some other way.
It only reads: it never sets up, indexes, repairs or installs anything, and it uses no network.
Each problem comes with the command that fixes it.
It exits 0 when everything is healthy, 1 when the repo is not set up or its index is out of date, and 2 when the install, a parser, the root or the index is broken.

## Keeping an index current

```text
$ mimry status
! my-app is out of date - 1 file changed, 1 new since the last index
    changed  src/auth/session.py
    new      src/auth/magic_link.py
  Indexed 5 minutes ago · at commit d7bf046
  3,105 files · 6,859 symbols · 10,749 links
  Languages: Python 1,840, TypeScript 610, Markdown 300, Go 150, Rust 90, Java 45, and 4 more
! The index is behind the working tree - 1 file changed, 1 new. The next query updates it; `mimry reindex` updates it now.

$ mimry reindex
OK Updated the index for my-app in 2.2s
  1 file changed, 1 added
    changed  src/auth/session.py
    added    src/auth/magic_link.py
  3,106 files · 6,871 symbols · 10,762 links
```

Query commands check the index first.
When files changed since the last index, `find`, `explain`, `path`, `why` and the other lookups update it before they answer, and print `Reindexed first`.
`mimry reindex` is for updating the index ahead of time, not a step you must run after each change.

## Prompt hook and turn-end hook

`mimry install --platform claude-code` adds a `UserPromptSubmit` hook that runs `mimry hook-prompt`, along with the other hooks, at user level and with `--project`.
For each submitted task it ranks the prompt against the index, as `find` does, and adds a note naming the files MIMRY ranks first, with the lines to read, and the `mimry preflight` command for the full pack.
The note is at most 800 characters and names at most five files.
It prints nothing for a slash command, for a prompt under five words once code blocks and links are removed, for a chat prompt that names no code, for a prompt with the same words as an earlier one in the session, for a repo with no index, and for an index past 20,000 files or with a graph over 80 MB, where a search takes about three seconds.
A prompt names code when it has an identifier, a source file name, or a word that appears in an indexed file path.
The hook never refreshes the index, and it logs each query with the session id, so session feedback and `mimry stats` see it.
`MIMRY_PROMPT_HOOK=0` turns it off, and `mimry install --platform claude-code --no-prompt-hook` leaves it out, removing it from an install that has it.
It is on by default with Claude Code's hooks and is not part of the Claude Code plugin, which ships the default hooks only.

The hooks also add a `Stop` hook that runs `mimry hook-stop` in the background when a turn ends.
It closes the turn's open feedback window and flushes the session feedback, so the record is written without waiting for the next command.
`mimry install --refresh`, which `mimry upgrade` runs, adds it to installs made before it existed.

Claude Code also gets a `SubagentStart` hook that runs `mimry hook-subagent` when a subagent starts.
In a folder MIMRY has set up, it adds a short note as context that names `mimry preflight` and `mimry find`.
When the parent session's `latest.md` context pack was written in the last 30 minutes, the note also names that pack and its top files.
The note stays under 600 characters, and the hook prints nothing in a folder MIMRY has not set up.
Claude Code also gets a `SessionStart` hook that runs `mimry hook-session` on startup, resume, clear and compact.
In a folder MIMRY has set up, it adds the same rules the subagent note gives and a short map of the repository from the index: the folders with the most indexed files, each with its most connected classes and functions.
The map is cached in `.mimry/` for the index it was built from, and the note stays under 2000 characters.
Codex has no such event.

### Name the files for each task

The prompt hook adds a note next to the hooks in Claude Code.
When you submit a task, the hook ranks it against the index and adds a short note naming the files MIMRY ranks first, with the lines to read.
The note stays under 800 characters, and the hook prints nothing for a slash command, a prompt under five words, a chat prompt that names no code, a prompt repeated in the same session, or a repo over 20,000 indexed files or with a graph over 80 MB.
A prompt names code when it has an identifier, a source file name, or a word that appears in an indexed file path.
It is on by default with the hooks. Add `--no-prompt-hook` to leave it out:

```bash
mimry install --platform claude-code --no-prompt-hook
```

On a small repo it adds about half a second to each prompt, most of it loading the search code.
Set `MIMRY_PROMPT_HOOK=0` in the environment Claude Code starts in to turn it off without removing it.
Running `mimry install --platform claude-code --no-prompt-hook` again removes it.

The hooks also add a Stop hook.
When a turn ends it closes that turn's feedback window and writes the session's feedback, so the record does not wait for your next command.

## Stats

### See the tokens MIMRY saved

`mimry stats` shows the tokens MIMRY saved in this session and across the repo.
It counts a ranged Read (one with `offset` or `limit`) of a file MIMRY named in the session, as the tokens of the rest of the file.
A search the hooks answer from the index counts as one search, never as tokens.
It also counts the searches each session made, through MIMRY (a `mimry` query in the shell or a MIMRY MCP query tool) and with grep (the Grep and Glob tools, or `rg`, `grep`, `git grep` or `Select-String` over the tree, not a filter on a pipe).
It prints them as `Searches: 34 through MIMRY, 120 with grep/Glob (22% MIMRY)`, for the session and for the repo, and prints nothing for a scope with no search.
`--json` gives each scope `searches` with `mimry`, `grep` and `share` (MIMRY's share, or `null` when there is no search).
Tokens are estimated as characters / 4, so every number is about, not exact.
If the hooks have left no record in the repo, `mimry stats` says so instead of showing zeros.
To show the session total in Claude Code's status line, set this in your Claude Code settings:

```json
{"statusLine": {"type": "command", "command": "mimry stats --statusline"}}
```

For more than one number, install the status bar, a separate Claude Code plugin:

```text
/plugin marketplace add jbacalso24/mimry
/plugin install mimry-bar@mimry
```

It is one line above the prompt: whether the index is fresh, this session's MIMRY lookups and greps, and how many of the files edited after a lookup were in MIMRY's top 5.
A file the session created is not counted, since no lookup could have named it.
`More` adds the last query with its top files, and buttons to reindex, run `mimry doctor` or open the context pack.
While an index run is going, the line shows its current step.
Hide it for one repository with `Hide`, and bring it back with `/mimry-bar`.
It needs a Claude Code version that can load mods, and everything it shows comes from this machine.

## Output

Every command answers the same way: one line that says what happened, a few indented details, and a next step only when something needs doing.
Add `--verbose` (`-v`) to any command for paths, scores, and raw ranking reasons.
Colour is used only on an interactive terminal, and `NO_COLOR=1` turns it off.
Piped and captured output always uses plain ASCII marks, so scripts and agents see the same text on every platform.

## Exit codes

Scripts and hooks can tell an answer from a miss by the exit code.

| Situation | Exit code |
| --- | --- |
| Answer found | 0 |
| `find`, `related`, `semantic` or `history` with a real query and no matches | 1 |
| `history` outside a git repository, or in one with no commits yet | 1 |
| A named target that does not exist: `symbol`, `callers`, `callees`, `impact`, `why`, or a `path` source or target that looks like a file path and is not indexed | 1 |
| Empty or whitespace-only task or query | 2 |
| Invalid argument values, such as a bad depth or outcome | 2 |

A name that several symbols share exits 0 and lists the candidates with their `path:line`.
A function inside a class, such as a Python method, is shown as kind `method` with its owner, as `Store.save`, in these lists and in `--json`.
`Store.save` picks that method for `symbol`, `callers`, `callees` and `impact` when no symbol has the whole dotted name.
Add `--file <path>` when they are in different files, or `--line N` (or `--file <path>:N`) when some share one.
A `--line` that starts no candidate and spans none exits 1 and lists the candidates.
`path` between two indexed names with no connection also exits 0, because that is an answer.
`status` keeps its own codes: 1 when MIMRY is not set up, 2 when the index is not current.
`hook-check`, `hook-refresh`, `hook-compact`, `hook-session`, `hook-prompt`, `hook-stop` and `hook-subagent` always exit 0, so a hook never fails the agent's tool call or prompt.
With `--json`, the JSON is printed and the exit code is the same.

## Inferred edges

Each graph edge is either `EXTRACTED` or `INFERRED`.
`EXTRACTED` means MIMRY read the relation directly from the source, such as a call within the same file or to a function imported by an exact import.
`INFERRED` means MIMRY picked the target without an exact import to back it, such as a call through a package re-export or a method of an imported file.
`mimry path`, `mimry callers`, `mimry callees` and `mimry impact` add ` (inferred)` to an inferred row, and print a note when one is shown.
A call on a receiver whose type MIMRY could not read is matched by name only, and its row says ` (name only)` instead.
An HTTP request linked to the route that answers it says ` (route match)`.
Extracted rows print exactly as before.
With `--json`, each result or step carries a `confidence` field set to `EXTRACTED` or `INFERRED`.
It also carries `resolved_by`, which says how the call reached its target: `scip` (named by the repository's `index.scip`, see [supported languages](languages.md#compiler-indexes-scip)), `type` (through the receiver's declared type, `super`, or a base of `self`), `scope` (the same file or class, or the same Go package), `import`, `route` (an HTTP request matched to its route), or `name` (matched by name only).
A callers or callees row matched by name also carries `same_name`, the number of other functions or methods with that name, and it is left out when there are none.

Some calls cannot be linked: the receiver's type is unknown and more than one method has that name.
`mimry callers` and `mimry impact` count them below the results and list the first few, so a short list is not mistaken for a complete one:

```text
2 other calls to "fetch" could not be linked to a definition: app.py:9, app.py:13
```

With `--json`, `callers` adds `unlinked`, with `name`, `count` and `calls` (each a `path` and `line`), and leaves it out when every call is accounted for.
`calls` is empty when there are more than 20.
`impact` always has `unlinked`, a list with one entry per target name.
Calls that MIMRY knows go to a library are not counted.

The MCP tools `mimry_symbol` (with `relations`), `mimry_path` and `mimry_impact` return the same field.
For `callers` and `callees` at depth 2 or 3, a result is `EXTRACTED` only when some shortest chain to it uses extracted edges throughout.

## Symbol code and callers

`mimry symbol <name> --source` prints one symbol's code with its direct callers, so an agent needs one call instead of a lookup, a file read and a `callers` run.
The code is read from disk and checked against the index, and it is capped at 150 lines and 8,000 characters; when it is cut, the output names the lines left out.
A file that may hold a secret gives no code, but the location and callers are still shown.
`--file` and `--line` pick one symbol when several share the name, with the same meaning as on `mimry callers`.
Markdown headings have no callers, so only their code is shown.

## Impact

`mimry impact` answers what breaks if a change lands, before you make it.
Give it a symbol name or a repo-relative file path, or pass `--changed` to check the symbols and files that differ from HEAD.
A file path covers every symbol defined in it, except locals.
A variable or nested function inside a function, method or component body is not a target; the enclosing body is.
`--changed` checks each edited symbol, whose line range overlaps a changed hunk, and each untracked file, whose symbols all count.
When none of a changed file's symbols has a caller, `--changed` uses the tests that `mimry impact <file>` selects for that file, and lists the file in `fallback`.
Document headings and SQL tables are not code, so they are never targets; a changed Markdown file still counts for importers.

The answer starts with a summary line, then the targets, the callers grouped by how many calls away they are, the files that import the target file directly, the referencing files, and the tests to run.
Referencing files are files that name the target without importing it: code that queries a table or calls a procedure, or a doc that links to the file.
An edge counts only when it ends on a target symbol or on the target file itself, so a query on one table in a schema file does not list files that use its neighbours.
Test files are those among the callers, importers or referencing files, and the test command is the project's own (`uv run pytest` runs with the test files appended).
`--changed` and `--base` also list the functions, methods and classes that the diff removed or renamed, under `Removed`, as `name (path:line at base)`.
A symbol counts as removed when its file had it at the base and no longer has it, and a deleted file counts the same way.
Each one lists the calls in the indexed files that still name it, or `no remaining uses found`.
The summary adds `N removed symbols still used` when a removed symbol has a caller, and `--json` gets a `removed` list (`name`, `path`, `line`, `kind`, `still_used_by`) only when there is one.

```bash
mimry impact a
mimry impact app/chain.py --depth 2
mimry impact --changed --json
```

```text
a: 1 direct source caller, 2 source callers within 3 calls, 2 importing files, 0 referencing files, 1 test file.

Targets (1)
  a (app/chain.py:1)

Direct callers (1)
  b (app/chain.py:5)

Callers 2 calls away (1, +1 in tests)
  c (app/chain.py:9)

Importing files (2)
  app/importer.py
  tests/test_chain.py

Tests to run (1)
  uv run pytest tests/test_chain.py
```

Text output leaves out callers in test files, which already appear under `Tests to run`; their count is shown in each depth heading.

`--json` returns `targets`, `callers` (each with `name`, `kind`, `path`, `line`, `depth`, `confidence` and `test`, and including test callers), `importers`, `referencing_files`, `tests`, `fallback`, `test_command` and `summary`.
The MCP tool `mimry_impact(target, file, changed, depth, root)` returns the same payload.

## History

`mimry history "<query>"` finds the commits that added, removed or renamed the files a task is about.
Git records that history, and MIMRY keeps it in the index, so a query like "share extension removed" finds the commit that deleted the Share Extension files.
Each match shows its short hash, date and subject, then up to eight changed paths with their status: `removed`, `added`, `renamed`, or `changed`.
A rename shows the new path, then the old one in parentheses, as in `renamed  src/core.py (from src/app.py)`.
A query that names a file, such as `app.py` or `src/core.py`, matches only the commits that touched that path, not every commit with the same words.
Matches rank by BM25 over the subject, body and changed paths, and a newer commit comes first on a tie.
`--limit` sets how many commits to show (default 10), and `--json` prints the same answer for tools.
`--in <ref>` says whether each match is in a branch, tag or commit, and it can be repeated: `--in v1.2 --in release/prod`.
A commit reachable from the ref answers `in <ref>: yes`.
When the ref lacks the commit but holds the same patch under another hash, the answer names that commit as `yes, as <sha> (cherry-picked)`.
Otherwise the answer is `not found in <ref>`, which does not prove the change is missing: a squash merge or an edited backport has no matching patch.
An unknown ref exits 2 and names it.
On a shallow clone a commit the ref does not reach answers `unknown`, because the clone may simply lack that history.
The MCP tool takes the same refs as `refs`, and its JSON adds `refs` and an `inRefs` list per commit.

The index keeps the newest 5000 non-merge commits, and each `mimry index` adds only the commits since the last one.
A rewritten history, such as an amended or rebased HEAD, rebuilds the stored commits.
Renames are found only when the file content is identical, because inexact rename detection makes git fetch file contents one at a time in a partial clone.
A shallow clone indexes the commits it has, and the output says `shallow history`.
Outside a git repository, or in one with no commits yet, `mimry history` says so and exits 1.
When `mimry preflight` names a file path that the index lacks but the history removed or renamed, it adds one `History:` line for that path, up to two in all, to its output and the context pack.

History searches what each commit did to the files, not the text inside the diff.
For a string that a commit added or removed, use `git log -S "<text>"` or `git log -G "<regex>"`.

```bash
mimry history "share extension removed"
mimry history "login" --limit 5 --json
mimry history "parser edge" --in v1.2 --in release/prod
```

```text
Commits for "share extension removed"

  5cf2d2e  2026-10-16  Remove the Share Extension target
      removed  ShareExtension/Info.plist
      removed  ShareExtension/Share.swift
```

## Benchmark your repository

`mimry bench` checks how well MIMRY finds the files your own changes touched.
It takes the last 20 merged pull requests on the first-parent history of HEAD (`--tasks` sets the count) and replays each one.
A merge commit's task is its branch title, which is the first non-empty line of its body.
A squash commit's task is its subject without ` (#N)`, plus the first paragraph of its body.
A first paragraph made only of commit bullets or trailers, such as `Co-authored-by:`, is left out.
The files the pull request modified are the answer, leaving out `CHANGELOG*` and lock files.
Files it added are not counted, because they do not exist at the base and MIMRY cannot rank them.
A pull request that touches more than 30 files, or modifies no file left after the exclusions, is passed over and counted.
Release, version-bump and dependency-bot commits (by subject, such as `Release 0.4.0`, `Bump foo from 1.0 to 1.1` or `chore(deps): update x`, with any leading emoji or `:shortcode:` ignored) and commits that change only manifests, lock files and pre-commit config are passed over too, and counted under their own reason.
For each task, MIMRY indexes the commit's base in a throwaway worktree with its own cache, then runs `mimry find` with the task text.
The run never touches your working tree or your index, and it makes no network or model calls.

Each task reports:

- **Files**: how many existing files the pull request modified.
- **First gold rank**: the best position of one of those files in the top 10, or `-` when none is there.
- **Recall@5**: the share of those files in the top 5.
- **Tokens**: an estimate of reading files in MIMRY's order, charged up to the last changed file in the top 10. It is `-` when none is in the top 10.
- **find ms**: the wall time of the `mimry find` process. It includes starting Python, not only the search.

The summary gives the mean recall@5 and recall@10, the median first gold rank (over tasks where a changed file was found), the share of tasks with a changed file at rank 1, the median tokens of those tasks, and the median and 95th-percentile find time, with process start included.

Read it with these limits in mind.

- Changed files are a proxy for "the files the task needed". A pull request can touch files that were not needed, and a needed file can be missing from its diff.
- Files the pull request adds are not counted at all, since MIMRY cannot rank a file that does not exist at the base.
- Tokens are an estimate at 4 bytes per token, charged for each file's first 2,000 lines at the base commit.
- Times depend on the machine, so compare runs made on the same one.
- The history needs merge commits or squash commits whose subject ends with `(#N)`. Otherwise the command says so and exits 0.

Pass `--keep` to keep the temporary checkout and print its path, which is useful for checking a task by hand.
Pass `--json` for every task and the summary as JSON.

## Recursive plan trees

`mimry plan` stores explicit, user-authored plan trees: one root with ordered children, each of which can be split again.
It stores and renders the tree only; it does not generate plans, execute work, or track progress.

```bash
mimry plan new "Ship feature" --name ship-feature
mimry plan split <plan-id> <root-node-id> --child "Design" --child "Implement"
mimry plan tree <plan-id>          # also --json or --md
mimry plan check <plan-id>
mimry plan list
```

```text
Ship feature [node-...]
|-- Design [node-...]
`-- Implement [node-...]
```

`split` works on leaves only, and repeated `--child` arguments set sibling order.
Trees are canonical versioned JSON under `.mimry/plans/`, written atomically.
IDs, projections, and the semantic SHA-256 from `mimry plan digest` exclude paths, timestamps, locale, and formatting.
With `MIMRY_MCP_TOOLS=all` (see [manual MCP setup](agents.md#manual-mcp-setup)), MCP exposes read-only parity (`mimry_plan_tree`, `mimry_plan_check`, `mimry_plan_digest`, `mimry_plan_list`); changing a plan is CLI-only.
