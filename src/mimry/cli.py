from __future__ import annotations

import gc
import os
import sys

from mimry import configure_console


def _positive_int(value: str) -> int:
    import argparse

    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def _non_negative_int(value: str) -> int:
    import argparse

    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("must be a non-negative integer")
    return number


def build_parser():
    # Imported here, not at module load: `hook-check` runs before every
    # agent tool call and must not pay for the indexing stack it never
    # uses.
    import argparse

    from . import __version__
    from .commands import (
        cmd_adapters,
        cmd_bench,
        cmd_brief,
        cmd_cache_wipe,
        cmd_callees,
        cmd_callers,
        cmd_context,
        cmd_digest,
        cmd_embed_download,
        cmd_embed_status,
        cmd_explain,
        cmd_export,
        cmd_feedback,
        cmd_find,
        cmd_git_hooks,
        cmd_history,
        cmd_impact,
        cmd_index,
        cmd_init,
        cmd_outline,
        cmd_path,
        cmd_plan_check,
        cmd_plan_digest,
        cmd_plan_list,
        cmd_plan_new,
        cmd_plan_split,
        cmd_plan_tree,
        cmd_preflight,
        cmd_refresh,
        cmd_related,
        cmd_report,
        cmd_roots,
        cmd_route,
        cmd_semantic,
        cmd_stats,
        cmd_status,
        cmd_symbol,
        cmd_watch,
        cmd_why,
    )
    from .doctor import cmd_doctor
    from .hook import (
        cmd_hook_check,
        cmd_hook_compact,
        cmd_hook_prompt,
        cmd_hook_refresh,
        cmd_hook_session,
        cmd_hook_stop,
        cmd_hook_subagent,
    )
    from .installer import cmd_install, cmd_uninstall, platform_help
    from .upgrade import cmd_upgrade

    p = argparse.ArgumentParser(
        prog="mimry",
        description=(
            "MIMRY: local repo memory for AI coding agents. Commands run on the current"
            " folder unless you pass --root."
        ),
    )
    p.add_argument("--version", action="version", version=f"mimry {__version__}")
    p.add_argument(
        "--root",
        default=".",
        help="Repo/folder to operate on (default: current working directory)",
    )
    # The metavar keeps the usage line short; argparse would list every
    # command name in it.
    sub = p.add_subparsers(dest="command", required=True, metavar="<command>", title="commands")
    s = sub.add_parser(
        "init",
        help="Initialize MIMRY metadata and ignore .mimry/ in Git worktrees",
        description=(
            "Set up MIMRY for this repo: create the .mimry/ folder, ignore it in Git (in Git's"
            " global ignore file, or in .gitignore when that file cannot be written), and keep"
            " the index outside the repo. Run `mimry index` next to build the index."
        ),
    )
    s.add_argument(
        "--root-type",
        default="repo",
        help="Folder type recorded for this root (default: repo). Nothing else reads it yet",
    )
    s.add_argument(
        "--no-global-gitignore",
        action="store_true",
        help="Do not add .mimry/ to Git's global ignore file; write it to .gitignore instead",
    )
    # init never builds the graph; accepted for old scripts.
    s.add_argument(
        "--skip-graph",
        dest="skip_graph",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    s.set_defaults(func=cmd_init)
    full_help = "Re-read and re-parse every file instead of reusing unchanged ones"
    for name, summary in (
        ("index", "Build or update the index of this repo's files and symbols"),
        ("reindex", "Update the index now, instead of waiting for the next query"),
    ):
        s = sub.add_parser(name, help=summary)
        s.add_argument("--full", action="store_true", help=full_help)
        s.set_defaults(func=cmd_index)
    s = sub.add_parser("refresh", help="Run internal graph build, MIMRY index, then status")
    s.add_argument("--full", action="store_true", help=full_help)
    s.set_defaults(func=cmd_refresh)
    s = sub.add_parser(
        "preflight",
        help="Readiness check and task context; reindexes first when files changed",
    )
    s.add_argument("task", help="Task description to build the context pack around")
    s.add_argument(
        "--force-refresh",
        action="store_true",
        help="Run the full refresh (graph build + MIMRY index) before context generation",
    )
    s.add_argument(
        "--semantic",
        action="store_true",
        help="Blend local-only semantic chunks into context file selection",
    )
    s.add_argument(
        "--files",
        action="append",
        metavar="PATH[,PATH...]",
        help="Files the task names; the pack shows the files around them",
    )
    s.set_defaults(func=cmd_preflight)
    s = sub.add_parser(
        "status",
        help="Show whether the index is current and what changed since it was built",
        description=(
            "Report whether the index is current, and list the files that changed since it was"
            " built. Exit code: 0 when current, 1 when MIMRY is not set up, 2 when out of date."
        ),
    )
    s.add_argument(
        "--verify",
        action="store_true",
        help="Re-hash every file instead of trusting unchanged metadata, like git",
    )
    s.set_defaults(func=cmd_status)
    s = sub.add_parser(
        "doctor",
        help="Run read-only installation, parser, index, and cache diagnostics",
        description=(
            "Run read-only installation, parser, index, and cache diagnostics."
            " Troubleshooting: https://github.com/jbacalso24/mimry/blob/main/docs/troubleshooting.md"
        ),
    )
    s.add_argument("--json", action="store_true", help="Print a stable structured JSON report")
    s.add_argument(
        "--verify",
        action="store_true",
        help="Re-hash indexed files while checking freshness; still performs no writes",
    )
    s.set_defaults(func=cmd_doctor)
    # Own parser, so the `update` usage line says `mimry update`.
    upgrade_description = (
        "Upgrade MIMRY to the latest release. `mimry update` is an alias for this command."
    )
    # No help= on update keeps it out of the command list.
    for name, listed in (("upgrade", "Upgrade MIMRY to the latest release"), ("update", None)):
        extra = {} if listed is None else {"help": listed}
        s = sub.add_parser(
            name,
            prog=f"mimry {name}",
            description=upgrade_description,
            **extra,
        )
        s.add_argument(
            "--stop-servers",
            action="store_true",
            help="Stop running MIMRY MCP servers first; open agents must reconnect afterwards",
        )
        s.set_defaults(func=cmd_upgrade)
    s = sub.add_parser("watch", help="Poll for changes and refresh when they settle")
    s.add_argument(
        "--interval",
        type=float,
        default=2.0,
        help="Polling interval in seconds (default 2s, minimum 0.5s)",
    )
    s.set_defaults(func=cmd_watch)
    s = sub.add_parser("git-hooks", help="Manage git hooks for auto-refresh")
    s.add_argument("action", choices=("install", "uninstall", "status"))
    s.set_defaults(func=cmd_git_hooks)
    s = sub.add_parser("export", help="Export graph in multiple formats")
    s.add_argument(
        "--format",
        required=True,
        choices=["html", "graphml", "cypher", "obsidian"],
        help="Export format",
    )
    s.add_argument(
        "--out",
        help=(
            "Output path (default under .mimry/mimry-out/export/: graph.html, graph.graphml or"
            " graph.cypher for those formats, and an obsidian folder for obsidian)"
        ),
    )
    s.add_argument(
        "--force",
        action="store_true",
        help="Write into a non-empty --out directory MIMRY did not create; nothing is deleted",
    )
    s.add_argument(
        "--open",
        action="store_true",
        help="Open HTML file in browser (HTML format only)",
    )
    s.set_defaults(func=cmd_export)
    s = sub.add_parser("adapters", help="List built-in and planned MIMRY adapter plugins")
    # No planned adapters, so this does nothing; kept for old scripts.
    s.add_argument("--active-only", action="store_true", help=argparse.SUPPRESS)
    s.set_defaults(func=cmd_adapters)
    s = sub.add_parser("find", help="Rank files that match a query, best match first")
    s.add_argument("--everywhere", action="store_true", help="Search the whole indexed repository")
    s.add_argument("query", help="Words to look for, such as a file name, symbol or topic")
    s.add_argument(
        "--limit", type=_positive_int, default=10, help="Results per page (default: 10)"
    )
    s.add_argument(
        "--offset",
        type=_non_negative_int,
        default=None,
        help=(
            "Page through results: skip this many matches that pass the filters, then show"
            " --limit. Pass 0 for page one. Leave it out for the compact top results, which can"
            " rank differently from page one"
        ),
    )
    s.add_argument(
        "--language",
        action="append",
        default=[],
        help=(
            "Only files in this language, by extension or indexed symbols;"
            " py, ts and rs work (repeatable)"
        ),
    )
    s.add_argument(
        "--path-glob",
        action="append",
        default=[],
        help="Include repository-relative path glob (repeatable)",
    )
    s.add_argument(
        "--exclude-glob",
        action="append",
        default=[],
        help="Exclude repository-relative path glob (repeatable)",
    )
    s.add_argument(
        "--semantic",
        action="store_true",
        help="Blend local-only semantic chunks into normal FTS/graph/feedback ranking",
    )
    s.add_argument("--snippets", action="store_true", help="Include bounded live-source snippets")
    s.add_argument("--snippet-lines", type=int, default=8, help="Maximum lines per snippet")
    s.add_argument("--snippet-chars", type=int, default=800, help="Maximum characters per snippet")
    s.add_argument(
        "--snippet-total-lines", type=int, default=40, help="Maximum snippet lines overall"
    )
    s.add_argument(
        "--snippet-total-chars", type=int, default=4000, help="Maximum snippet characters overall"
    )
    s.set_defaults(func=cmd_find)
    s = sub.add_parser(
        "semantic",
        help="Local-only semantic search over bounded path/symbol/adapter/content-hint chunks",
        description=(
            "Search by meaning rather than exact words, locally, over chunks of file paths,"
            " symbols and content. Run `mimry semantic index` to rebuild the chunks and"
            " `mimry semantic status` to check them."
        ),
    )
    s.add_argument("query", nargs="?", help='Query text, or "index"/"status"')
    s.add_argument("--limit", type=int, default=10, help="How many matches to show (default 10)")
    s.set_defaults(func=cmd_semantic)
    s = sub.add_parser(
        "related",
        help="Find files connected to a query through the code graph",
        description="List files connected to a query through the code graph, best match first.",
    )
    s.add_argument("query", help="Words, a file name or a symbol to find related files for")
    s.add_argument("--limit", type=int, default=10, help="How many files to show (default 10)")
    s.set_defaults(func=cmd_related)
    s = sub.add_parser(
        "route",
        help="Recommend an agent role, context packs, risks, files, and verification for a task",
    )
    s.add_argument("query")
    s.add_argument(
        "--limit", type=int, default=8, help="How many likely files to consider (default 8)"
    )
    s.add_argument(
        "--json", action="store_true", help="Print the structured route payload as JSON"
    )
    s.set_defaults(func=cmd_route)
    s = sub.add_parser("brief", help="Write a role-aware markdown agent brief for a task")
    s.add_argument("query")
    s.add_argument(
        "--agent",
        required=True,
        help="Agent role: backend/frontend/mobile/reviewer/qa/docs/tooly/general",
    )
    s.add_argument(
        "--limit", type=int, default=8, help="How many likely files to list (default 8)"
    )
    s.set_defaults(func=cmd_brief)
    s = sub.add_parser(
        "symbol",
        help="Find where a function, class or Markdown heading is defined",
        description=(
            "Look up a function, class or Markdown heading by name, and print where it is"
            " defined. When no symbol matches, it lists files with a similar name."
        ),
    )
    s.add_argument("name", help="Function, class or heading name; part of a name works")
    s.add_argument(
        "--source",
        action="store_true",
        help="Print the symbol's code, read from disk, with its direct callers",
    )
    s.add_argument(
        "--file",
        help="Keep only the symbol defined in this file, when the name is shared"
        " (path:N also picks a line); needs --source",
    )
    s.add_argument(
        "--line",
        type=_positive_int,
        help="Keep the symbol that starts on this line, or else spans it, when the name"
        " is shared; needs --source",
    )
    s.set_defaults(func=cmd_symbol)
    s = sub.add_parser("context", help="Write a context pack for a task, without preflight checks")
    s.add_argument("query", help="The task to write the context pack for")
    s.add_argument(
        "--semantic",
        action="store_true",
        help="Blend local-only semantic chunks into context file selection",
    )
    s.set_defaults(func=cmd_context)
    f = sub.add_parser(
        "feedback", help="Record or inspect local agent usage feedback for this root"
    )
    f.add_argument("feedback_action", nargs="?", choices=("list", "show", "stats"))
    f.add_argument("feedback_id", nargs="?", help="Feedback ID for `mimry feedback show <id>`")
    f.add_argument("--query", help="Task query the agent worked on")
    f.add_argument(
        "--context",
        help="Context pack path used for suggestions, the one preflight printed",
    )
    f.add_argument(
        "--suggested",
        help="Comma-separated suggested files; defaults to parsing --context when available",
    )
    f.add_argument("--opened", help="Comma-separated files opened/inspected")
    f.add_argument("--changed", help="Comma-separated files changed")
    f.add_argument("--missed", help="Comma-separated important files MIMRY missed")
    f.add_argument("--ignored", help="Comma-separated suggested files ignored as not useful")
    f.add_argument(
        "--verification", help="Short verification summary, e.g. 'uv run pytest -q passed'"
    )
    f.add_argument(
        "--outcome",
        choices=("passed", "failed", "blocked", "partial", "unknown"),
        default="unknown",
    )
    f.add_argument("--notes", help="Optional bounded note; no source contents or secrets")
    # Both spellings share one dest; usage shows the first only.
    f.add_argument(
        "--from-json",
        "--json",
        dest="from_json",
        metavar="FILE",
        help=(
            "Read the feedback payload from a JSON file. --json is the older name and still"
            " works; use --from-json"
        ),
    )
    f.add_argument(
        "--from-commit",
        nargs="?",
        const="HEAD",
        default=None,
        help="Record feedback from a commit's changed files and the last preflight before it "
        "(used by the post-commit hook)",
    )
    f.add_argument("--limit", type=int, default=10, help="Limit for `mimry feedback list`")
    f.set_defaults(func=cmd_feedback)
    s = sub.add_parser(
        "explain",
        help="Explain top files, symbols, relationship evidence, and verification for a task",
    )
    s.add_argument("query")
    s.add_argument("--limit", type=int, default=5, help="How many top files to show (default 5)")
    s.set_defaults(func=cmd_explain)
    s = sub.add_parser(
        "path", help="Find a graph relationship path between two files/symbols/queries"
    )
    s.add_argument("source")
    s.add_argument("target")
    s.add_argument(
        "--json", action="store_true", help="Print the path as JSON, with each step's confidence"
    )
    s.set_defaults(func=cmd_path)
    for relation, func in (("callers", cmd_callers), ("callees", cmd_callees)):
        s = sub.add_parser(
            relation,
            help=f"List the functions that {'call' if relation == 'callers' else 'are called by'}"
            " a function, from the graph",
        )
        s.add_argument("name")
        s.add_argument(
            "--depth",
            type=int,
            choices=(1, 2, 3),
            default=1,
            help="How many calls away to follow, 1 to 3 (default 1)",
        )
        s.add_argument(
            "--file",
            help="Keep only the symbol defined in this file, when the name is shared"
            " (path:N also picks a line)",
        )
        s.add_argument(
            "--line",
            type=_positive_int,
            help="Keep the symbol that starts on this line, or else spans it, when the name"
            " is shared",
        )
        s.add_argument("--json", action="store_true", help="Print the structured answer as JSON")
        s.set_defaults(func=func)
    s = sub.add_parser(
        "impact",
        help="Show what a change touches: callers by depth, importing files, and the tests to run",
    )
    s.add_argument("target", nargs="?", help="A symbol name, or a repo-relative file path")
    s.add_argument(
        "--changed",
        action="store_true",
        help="Use the symbols and files changed in the working tree against HEAD, instead",
    )
    s.add_argument(
        "--base",
        metavar="REF",
        help="Use the symbols and files changed since REF's merge base with HEAD, instead,"
        " including uncommitted work",
    )
    s.add_argument(
        "--file",
        help="Keep only the symbol defined in this file, when the name is shared"
        " (path:N also picks a line)",
    )
    s.add_argument(
        "--line",
        type=_positive_int,
        help="Keep the symbol that starts on this line, or else spans it, when the name is shared",
    )
    s.add_argument(
        "--depth",
        type=int,
        choices=(1, 2, 3, 4, 5),
        default=3,
        help="How many calls away to follow, 1 to 5 (default 3)",
    )
    s.add_argument("--json", action="store_true", help="Print the structured answer as JSON")
    s.set_defaults(func=cmd_impact)
    s = sub.add_parser(
        "outline",
        help="List a file's symbols with their line ranges, from the index, without reading it",
    )
    s.add_argument("file", help="A repo-relative file path, or the end of one")
    s.add_argument("--json", action="store_true", help="Print the structured answer as JSON")
    s.set_defaults(func=cmd_outline)
    s = sub.add_parser(
        "history",
        help="Find the commits whose message or changed files match a query",
        description=(
            "Find the commits whose message or changed files match a query, best match first."
            " Words match the commit message; a file name or path matches the files the commit"
            " changed."
        ),
    )
    s.add_argument(
        "query",
        help="Words from the commit message, or a file name or path the commit changed",
    )
    s.add_argument("--limit", type=int, default=10, help="How many commits to show (default 10)")
    s.add_argument(
        "--in",
        dest="refs",
        action="append",
        metavar="REF",
        help="Say whether each commit is in REF (a branch, tag or commit); repeat for more",
    )
    s.add_argument("--json", action="store_true", help="Print the matching commits as JSON")
    s.set_defaults(func=cmd_history)
    s = sub.add_parser("why", help="Explain why a file or symbol ranked for a task query")
    s.add_argument("surface")
    s.add_argument("--query", required=True, help="The task to rank the file or symbol for")
    s.add_argument(
        "--limit",
        type=int,
        default=25,
        help="How many ranked files to search for it; never fewer than 25 (default 25)",
    )
    s.set_defaults(func=cmd_why)
    s = sub.add_parser("report", help="Print the current MIMRY graph report")
    s.set_defaults(func=cmd_report)
    s = sub.add_parser(
        "digest",
        help=(
            "Print the canonical semantic digest of the active index (reproducible across roots"
            " and platforms)"
        ),
    )
    s.add_argument(
        "--json",
        action="store_true",
        help="Print the normalized canonical state instead of its hash",
    )
    s.set_defaults(func=cmd_digest)
    s = sub.add_parser(
        "bench",
        help="Measure MIMRY on this repo's recent merged pull requests (local only)",
        description=(
            "Replay the last merged pull requests of this repository: each PR's title is the"
            " task and its changed files are the answer. Runs entirely locally, in a throwaway"
            " worktree and cache; no network and no model calls. Your working tree and index"
            " are not touched."
        ),
    )
    s.add_argument(
        "--tasks",
        type=_positive_int,
        default=20,
        help="Number of recent merged pull requests to replay (default: 20)",
    )
    s.add_argument("--json", action="store_true", help="Print every task and the summary as JSON")
    s.add_argument(
        "--keep", action="store_true", help="Keep the temporary checkout and print its path"
    )
    s.set_defaults(func=cmd_bench)
    plan = sub.add_parser("plan", help="Store and render deterministic recursive plan trees")
    plan_sub = plan.add_subparsers(dest="plan_command", required=True)
    s = plan_sub.add_parser("new", help="Create a repo-scoped plan tree")
    s.add_argument("root_plan", help="Root plan text")
    s.add_argument("--name", help="Stable human-readable slug (normalized deterministically)")
    s.set_defaults(func=cmd_plan_new)
    s = plan_sub.add_parser("split", help="Split a leaf into ordered child subplans")
    s.add_argument("plan_id")
    s.add_argument("node_id")
    s.add_argument(
        "--child",
        action="append",
        required=True,
        help="Child subplan; repeat to define sibling order",
    )
    s.set_defaults(func=cmd_plan_split)
    s = plan_sub.add_parser("tree", help="Render a plan tree")
    s.add_argument("plan_id")
    projection = s.add_mutually_exclusive_group()
    projection.add_argument("--json", action="store_true", help="Print canonical JSON")
    projection.add_argument("--md", action="store_true", help="Print Markdown")
    s.set_defaults(func=cmd_plan_tree)
    s = plan_sub.add_parser("check", help="Validate plan structure without changing it")
    s.add_argument("plan_id")
    s.set_defaults(func=cmd_plan_check)
    s = plan_sub.add_parser("digest", help="Print the plan's canonical semantic SHA-256")
    s.add_argument("plan_id")
    s.set_defaults(func=cmd_plan_digest)
    plan_sub.add_parser("list", help="List local plan trees deterministically").set_defaults(
        func=cmd_plan_list
    )
    s = sub.add_parser("roots", help="List the folders MIMRY has indexed on this machine")
    s.add_argument(
        "--prune", action="store_true", help="Forget registered folders that no longer exist"
    )
    s.set_defaults(func=cmd_roots)
    i = sub.add_parser(
        "install",
        help="Install MIMRY as an agent skill for Claude Code, Codex, Hermes, or Agent Skills",
    )
    i.add_argument("--platform", help=platform_help())
    i.add_argument(
        "--project",
        action="store_true",
        help="Install into the current project instead of the user profile",
    )
    i.add_argument(
        "--dry-run", action="store_true", help="Show the destination without writing files"
    )
    i.add_argument(
        "--always-on",
        action="store_true",
        help="With --project, also install project always-on instructions",
    )
    i.add_argument(
        "--hooks",
        action="store_true",
        help=(
            "Install the hooks. Claude Code gets them by default, at user level and with"
            " --project; Codex gets them by default at user level, and needs this with"
            " --project"
        ),
    )
    i.add_argument(
        "--no-hooks",
        action="store_true",
        help="Do not install the hooks; the choice is kept, so --refresh will not add them",
    )
    i.add_argument(
        "--prompt-hook",
        action="store_true",
        help=(
            "Add the prompt hook that names the files to read first for each task. Claude Code"
            " gets it by default with its hooks"
        ),
    )
    i.add_argument(
        "--no-prompt-hook",
        action="store_true",
        help="Do not add the prompt hook; the choice is kept, so --refresh will not add it",
    )
    i.add_argument(
        "--status", action="store_true", help="Check install health for the target platform/scope"
    )
    i.add_argument(
        "--refresh",
        action="store_true",
        help=(
            "Rewrite the MIMRY skills already installed for every platform and this project,"
            " and add the default hooks an install lacks unless it opted out with --no-hooks"
        ),
    )
    i.add_argument(
        "--list-platforms",
        action="store_true",
        help="List supported install platforms and destinations",
    )
    i.add_argument(
        "--no-mcp",
        action="store_true",
        help="Do not register the MIMRY MCP server with the agent",
    )
    i.add_argument(
        "--no-global-gitignore",
        action="store_true",
        help="Do not add .mimry/ to Git's global ignore file",
    )
    i.set_defaults(func=cmd_install)
    u = sub.add_parser("uninstall", help="Remove a MIMRY agent skill install")
    u.add_argument("--platform", required=True, help=platform_help())
    u.add_argument(
        "--project",
        action="store_true",
        help="Remove from the current project instead of the user profile",
    )
    u.add_argument(
        "--always-on",
        action="store_true",
        help="With --project, also remove project always-on instructions",
    )
    u.add_argument(
        "--hooks",
        action="store_true",
        help=(
            "With --project, also remove the supported hooks. Claude Code's user-level hooks"
            " are always removed"
        ),
    )
    u.add_argument(
        "--no-mcp",
        action="store_true",
        help="Leave the MCP server registration in place",
    )
    u.add_argument(
        "--git-ignore",
        action="store_true",
        help="Also remove MIMRY's block from Git's global ignore file",
    )
    u.set_defaults(func=cmd_uninstall)
    st = sub.add_parser(
        "stats",
        help="Show the tokens MIMRY saved, estimated, for this session and all time",
    )
    st.add_argument("--json", action="store_true", help="Print the totals as JSON")
    st.add_argument(
        "--session",
        help="The Claude Code session id to total (default: the MIMRY_SESSION_ID variable)",
    )
    st.add_argument(
        "--statusline",
        action="store_true",
        help="Read Claude Code's status line JSON on stdin and print one line, or nothing",
    )
    # For the mimry-bar plugin, so it stays out of the help.
    st.add_argument("--bar", action="store_true", help=argparse.SUPPRESS)
    st.set_defaults(func=cmd_stats)
    # The hooks are internal: a parser without help stays out of
    # `mimry -h`. The installed hooks run them by name.
    for name, func in (
        ("hook-check", cmd_hook_check),
        ("hook-refresh", cmd_hook_refresh),
        ("hook-compact", cmd_hook_compact),
        ("hook-prompt", cmd_hook_prompt),
        ("hook-stop", cmd_hook_stop),
        ("hook-subagent", cmd_hook_subagent),
        ("hook-session", cmd_hook_session),
    ):
        sub.add_parser(name).set_defaults(func=func)
    # The same server as `mimry-mcp`, reachable as `uvx mimry mcp`:
    # package runners such as uvx only launch the script named after the
    # package.
    sub.add_parser("mcp", help="Run the MIMRY MCP stdio server (same as mimry-mcp)").set_defaults(
        func=_cmd_mcp
    )
    emb = sub.add_parser("embed", help="Manage the optional static-embedding model for find")
    emb_sub = emb.add_subparsers(dest="embed_command", required=True)
    emb_sub.add_parser(
        "download",
        help="Download the pinned embedding model once (64 MB, MIT, from Hugging Face)",
    ).set_defaults(func=cmd_embed_download)
    emb_sub.add_parser("status", help="Show whether embeddings are ready").set_defaults(
        func=cmd_embed_status
    )
    cache = sub.add_parser("cache", help="Manage MIMRY's index cache")
    cs = cache.add_subparsers(required=True)
    w = cs.add_parser("wipe", help="Delete this repo's cached index")
    w.add_argument(
        "--all",
        action="store_true",
        help=(
            "Turned off: MIMRY cannot yet clear every repo's cache safely, so this refuses and"
            " exits 2. Run --current in each repo instead"
        ),
    )
    w.add_argument(
        "--current",
        action="store_true",
        help="Delete this repo's cached index; this is also what runs with no flag",
    )
    w.set_defaults(func=cmd_cache_wipe)
    for name, command in sub.choices.items():
        if name not in {
            "hook-check",
            "hook-refresh",
            "hook-compact",
            "hook-prompt",
            "hook-stop",
            "hook-subagent",
            "hook-session",
            "plan",
            "cache",
            "embed",
            "mcp",
            "upgrade",
            "update",
        }:
            command.add_argument(
                "-v",
                "--verbose",
                action="store_true",
                help="Also show paths, scores and internal details",
            )
    return p


def _cmd_mcp(a) -> int:
    from .mcp_server import main as run_mcp_server

    # Tools default to the server's working directory, so --root picks
    # the repo.
    os.chdir(a.root)
    run_mcp_server([])
    return 0


HOOK_FAST_PATH = (
    "hook-check",
    "hook-compact",
    "hook-prompt",
    "hook-session",
    "hook-stop",
    "hook-subagent",
)


def _hook_root(args) -> tuple[str, str] | None:
    """(hook, root) if argv is exactly ``[--root R]`` and one of
    HOOK_FAST_PATH, else None.

    These hooks skip the command setup and the flush. hook-stop runs its
    own flush, and hook-prompt never refreshes the index.
    """
    rest = list(args)
    root = "."
    if len(rest) >= 2 and rest[0] == "--root":
        root, rest = rest[1], rest[2:]
    elif rest and rest[0].startswith("--root="):
        root, rest = rest[0].split("=", 1)[1], rest[1:]
    if len(rest) == 1 and rest[0] in HOOK_FAST_PATH:
        return rest[0], root
    return None


def _statusline_argv(args) -> bool:
    """True for exactly ``stats --statusline``.

    The status line runs this on every refresh, so it skips the parser.
    """
    return list(args) == ["stats", "--statusline"]


def _run_command(a):
    """Run a command, then close the session windows it may have closed.

    The command has released its index lock by now.
    """
    from pathlib import Path

    from .session import flush_session_feedback

    code = a.func(a)
    flush_session_feedback(Path(getattr(a, "root", None) or "."))
    return code


QUICK_HELP = """MIMRY: local repo memory for AI coding agents.

Get started:
  mimry install --platform claude-code   connect your agent
  mimry init && mimry index              set up this repo

Find code:
  mimry preflight "<task>"   the files to read first for a task
  mimry find "<query>"       files that match a query, best first
  mimry symbol <name>        where a function or class is defined
  mimry impact <name>        what a change to it reaches
  mimry outline <file>       a file's symbols with their line ranges

Check:
  mimry status               whether the index is current
  mimry doctor               diagnose the install and index
  mimry stats                what MIMRY saved your agents

All commands: mimry -h. One command: mimry <command> -h."""


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if not args:
        # A bare `mimry` gets a short guide, not argparse's error.
        configure_console()
        print(QUICK_HELP)
        return 0
    if _statusline_argv(args):
        from .savings import run_statusline

        configure_console()
        return run_statusline()
    hook = _hook_root(args)
    if hook is not None:
        from types import SimpleNamespace

        from .hook import (
            cmd_hook_check,
            cmd_hook_compact,
            cmd_hook_prompt,
            cmd_hook_session,
            cmd_hook_stop,
            cmd_hook_subagent,
        )

        name, hook_root = hook
        run = {
            "hook-check": cmd_hook_check,
            "hook-compact": cmd_hook_compact,
            "hook-prompt": cmd_hook_prompt,
            "hook-session": cmd_hook_session,
            "hook-stop": cmd_hook_stop,
            "hook-subagent": cmd_hook_subagent,
        }[name]
        configure_console()
        # One short lookup per process: collecting cycles while it loads
        # the graph takes a quarter of the time and frees nothing.
        gc.disable()
        return run(SimpleNamespace(root=hook_root))
    from pathlib import Path

    from .cache_safety import (
        CACHE_NOT_WRITABLE_HINT,
        IndexOutsideCacheError,
        UnsafeCachePathError,
        cache_write_denied,
    )
    from .lifecycle import INDEX_REBUILT_NOTE, rebuild_outdated_index
    from .plan import PlanError
    from .security import UnsafeRootError
    from .settings import IndexSettingsError
    from .state import (
        IndexSchemaMigrationError,
        StateCorruptionError,
        StateLockTimeoutError,
        UnsupportedIndexSchemaError,
    )
    from .storage import RootIdentityError, copied_folder_lines

    configure_console()
    a = build_parser().parse_args(argv)
    from . import ui

    try:
        try:
            return _run_command(a)
        except IndexSchemaMigrationError:
            if not hasattr(a, "root"):
                raise
            # Rebuild once, then retry the command.
            rebuild_outdated_index(Path(a.root).resolve())
            print(INDEX_REBUILT_NOTE, file=sys.stderr)
            return _run_command(a)
    except UnsupportedIndexSchemaError as exc:
        ui.fail("This index was built by a newer version of MIMRY", str(exc))
    except IndexSchemaMigrationError as exc:
        ui.fail("This index was built by an older version of MIMRY", str(exc))
    except StateCorruptionError as exc:
        ui.fail("MIMRY found damaged index data", str(exc))
    except StateLockTimeoutError as exc:
        ui.fail("Another MIMRY command is still using this index", str(exc))
    except UnsafeRootError as exc:
        ui.fail(str(exc))
    except RootIdentityError as exc:
        ui.fail(*copied_folder_lines(exc.recorded_root, exc.current_root))
    except IndexOutsideCacheError as exc:
        ui.fail("This repo's index is in another MIMRY cache", str(exc))
    except UnsafeCachePathError as exc:
        ui.fail(str(exc))
    except PermissionError as exc:
        if not cache_write_denied(exc):
            raise
        from .paths import cache_home

        ui.fail(f"MIMRY cannot use its cache at {cache_home()}", CACHE_NOT_WRITABLE_HINT)
    except PlanError as exc:
        ui.fail("Plan error", str(exc))
    except IndexSettingsError as exc:
        ui.fail("MIMRY could not read the index settings", str(exc))
    return 2


if __name__ == "__main__":
    sys.exit(main())
