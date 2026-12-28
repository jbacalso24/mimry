"""The Claude Code plugin's files, generated from the package.

``.claude-plugin/marketplace.json`` and ``plugins/mimry`` are committed
output. ``scripts/build_plugin.py`` writes ``plugin_files()`` to disk,
and ``tests/test_plugin.py`` fails when a committed file drifts from it.
"""

from __future__ import annotations

import json

from . import __version__
from .installer import _REFERENCES, hook_table, skill_body

NAME = "mimry"
DESCRIPTION = (
    "Local code search and MCP server for AI coding agents. Ranks the files a coding task touches."
)
HOMEPAGE = "https://github.com/jbacalso24/mimry"
PLUGIN_DIR = "plugins/mimry"
# The status bar is a plugin of its own: it is a Claude Code mod, which
# an older Claude Code cannot load. Only its manifest is generated.
BAR = "mimry-bar"
BAR_DIR = f"plugins/{BAR}"
BAR_DESCRIPTION = "A status bar for MIMRY: index state, lookups against greps, and hit rate."
BAR_MANIFEST = f"{BAR_DIR}/.claude-plugin/plugin.json"


def _json(data: object) -> str:
    return json.dumps(data, indent=2) + "\n"


def _uvx(*args: str) -> list[str]:
    # Pinned, so the plugin and the package are always the same version.
    return ["--from", f"mimry=={__version__}", *args]


def _hooks() -> dict:
    hooks = {}
    for event, rows in hook_table("claude-code").items():
        hooks[event] = []
        for matcher, subcommand, background in rows:
            handler: dict[str, object] = {
                "type": "command",
                "command": "uvx",
                "args": _uvx(NAME, subcommand),
            }
            if background:
                handler["async"] = True
            group: dict[str, object] = {"matcher": matcher} if matcher else {}
            hooks[event].append({**group, "hooks": [handler]})
    return {"hooks": hooks}


def _manifest(name: str, description: str) -> dict:
    return {
        "name": name,
        "version": __version__,
        "description": description,
        "homepage": HOMEPAGE,
        "repository": HOMEPAGE,
        "license": "MIT",
        "author": {"name": "Judison Bacalso", "url": "https://github.com/jbacalso24"},
    }


def plugin_files() -> dict[str, str]:
    """Every committed plugin file, keyed by its POSIX repo path."""
    files = {
        ".claude-plugin/marketplace.json": _json(
            {
                "name": NAME,
                "description": (
                    "MIMRY: finds the files a coding task touches, so your agent reads less."
                ),
                "owner": {"name": "Judison Bacalso"},
                "plugins": [
                    {"name": NAME, "source": f"./{PLUGIN_DIR}", "description": DESCRIPTION},
                    {"name": BAR, "source": f"./{BAR_DIR}", "description": BAR_DESCRIPTION},
                ],
            }
        ),
        f"{PLUGIN_DIR}/.claude-plugin/plugin.json": _json(_manifest(NAME, DESCRIPTION)),
        BAR_MANIFEST: _json({**_manifest(BAR, BAR_DESCRIPTION), "types": "./types/index.d.ts"}),
        f"{PLUGIN_DIR}/.mcp.json": _json(
            {"mcpServers": {NAME: {"command": "uvx", "args": _uvx("mimry-mcp")}}}
        ),
        f"{PLUGIN_DIR}/hooks/hooks.json": _json(_hooks()),
        f"{PLUGIN_DIR}/skills/mimry/SKILL.md": skill_body("bundled"),
    }
    for name, content in _REFERENCES.items():
        files[f"{PLUGIN_DIR}/skills/mimry/references/{name}"] = content
    return files
