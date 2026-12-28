from __future__ import annotations

import contextlib
import functools
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath, PureWindowsPath
from shutil import which

from . import __version__, ui
from .constants import MCP_QUERY_NAME
from .state import replace_path


@dataclass(frozen=True)
class McpCli:
    """Registration through the agent's own CLI, which owns its config
    format. ``{server}`` in ``add`` is the server's executable."""

    binary: str
    add: tuple[str, ...]
    remove: tuple[str, ...]
    # Exits 0 when the server is registered; None when no check
    # exists.
    status: tuple[str, ...] | None = None
    # The CLI splits the command on spaces, so a path with a
    # space breaks.
    splits_command: bool = False


@dataclass(frozen=True)
class McpJson:
    """Registration by merging an entry into the agent's JSON config."""

    path: Path
    key: str
    entry: Callable[[str], dict[str, object]]


@dataclass(frozen=True)
class MimryPlatform:
    key: str
    label: str
    project_path: Path
    global_path: Path
    always_on_file: Path | None = None
    hook_path: Path | None = None
    aliases: tuple[str, ...] = ()
    mcp: McpCli | McpJson | None = None


# Installs before .mimry_version held the version wrote this marker.
_OLD_MARKER = "0.1.0"
# Agents without MCP support; the skill alone covers them.
_NO_MCP = frozenset({"aider", "pi", "agents", "grok"})
# Hooks used to go in the shared settings.json; installs move them out.
_LEGACY_HOOK_PATHS = {"claude-code": Path(".claude") / "settings.json"}
# Agents whose hooks file is per machine: no Git exclude line needed.
_LOCAL_HOOK_KEYS = frozenset({"claude-code"})
_PLATFORM_ALIASES = {
    "claude": "claude-code",
    "claude-code": "claude-code",
    "windows": "claude-code",
    "codex": "codex",
    "hermes": "hermes",
    "agents": "agents",
    "skills": "agents",
    "opencode": "opencode",
    "kilo": "kilo",
    "aider": "aider",
    "copilot": "copilot",
    "vscode": "vscode",
    "copilot-vscode": "vscode",
    "claw": "claw",
    "openclaw": "claw",
    "droid": "droid",
    "factory": "droid",
    "trae": "trae",
    "trae-cn": "trae-cn",
    "kiro": "kiro",
    "cursor": "cursor",
    "gemini": "gemini",
    "devin": "devin",
    "amp": "amp",
    "antigravity": "antigravity",
    "antigravity-windows": "antigravity",
    "kimi": "kimi",
    "pi": "pi",
    "codebuddy": "codebuddy",
    "windsurf": "windsurf",
    "cline": "cline",
    "roo": "roo",
    "roo-code": "roo",
    "zed": "zed",
    "junie": "junie",
    "jetbrains": "junie",
    "grok": "grok",
}
_REFERENCES: dict[str, str] = {
    "workflow.md": (
        """# MIMRY workflow\n"""
        """\n"""
        """Use this when starting repo work, debugging, reviewing, or planning.\n"""
        """\n"""
        """## Fast path\n"""
        """\n"""
        """1. Run `mimry preflight \"<task>\"`. It sets the index up when it is missing and """
        """updates it when files changed; there is no need to reindex by hand.\n"""
        """2. Read the context pack that preflight names (printed as `Context pack:`) or """
        """`.mimry/mimry-out/context/brief-<agent>.md`, and the files MIMRY already listed """
        """before searching again.\n"""
        """3. For a function or class by name, use `mimry symbol \"<name>\"`; before changing """
        """it, run `mimry impact \"<name>\"`. For a topic, use `mimry find \"<query>\"`. To """
        """hand work to another agent, write `mimry brief \"<task>\" --agent <role>`.\n"""
        """4. Use `rg` or `git grep` for literal text, such as an error message or every use """
        """of a name before a rename, because they list every match.\n"""
        """5. Inspect source files directly before editing. Where a file lists `Read first: """
        """lines X-Y`, read those lines before the rest of the file.\n"""
        """\n"""
        """## Source of truth\n"""
        """\n"""
        """MIMRY narrows the search space. Source files, tests, build output, and user """
        """verification remain final truth.\n"""
    ),
    "commands.md": (
        """# MIMRY commands\n"""
        """\n"""
        """Common commands:\n"""
        """\n"""
        """```bash\n"""
        """mimry preflight \"<task>\"\n"""
        """mimry route \"<task>\"\n"""
        """mimry route \"<task>\" --json\n"""
        """mimry brief \"<task>\" --agent <role>\n"""
        """mimry status\n"""
        """mimry refresh\n"""
        """mimry context \"<task>\"\n"""
        """mimry find \"<query>\"\n"""
        """mimry related \"<query>\"\n"""
        """mimry symbol \"<name>\"\n"""
        """mimry why <file-or-symbol> --query \"<task>\"\n"""
        """mimry path \"<source>\" \"<target>\"\n"""
        """mimry callers \"<name>\"\n"""
        """mimry callees \"<name>\"\n"""
        """mimry impact \"<name or path>\"\n"""
        """mimry history \"<what changed>\"\n"""
        """mimry semantic \"<query>\"\n"""
        """```\n"""
        """\n"""
        """Prefer precise task queries over generic ones like `frontend` or `fix bug`.\n"""
    ),
    "mcp.md": (
        """# MIMRY MCP\n"""
        """\n"""
        """When MCP tools are available, prefer them over shell commands for lookup, """
        """preflight, context generation, and feedback.\n"""
        """\n"""
        """Primary workflow tools:\n"""
        """\n"""
        """- `mimry_status(root?)`\n"""
        """- `mimry_preflight(query, root?, force_refresh?, semantic?, files?)`\n"""
        """\n"""
        """Navigation and explanation tools:\n"""
        """\n"""
        """- `mimry_find(query, root?, limit?, semantic?)`\n"""
        """- `mimry_related(query, root?, limit?)`\n"""
        """- `mimry_symbol(name, root?, relations?, depth?, file?, line?, source?)`\n"""
        """  relations \"callers\" or \"callees\" lists the calls around a symbol; each """
        """result's `confidence` is `EXTRACTED` or `INFERRED`; check INFERRED ones first\n"""
        """- `mimry_path(source, target, root?)`\n"""
        """- `mimry_impact(target?, file?, changed?, base?, depth?, root?)`\n"""
        """- `mimry_why(surface, query, root?, limit?)`\n"""
        """\n"""
        """Feedback/tooling tools:\n"""
        """\n"""
        """- `mimry_feedback(query, root?, context?, suggested?, opened?, changed?, missed?, """
        """ignored?, verification?, outcome?, notes?)`\n"""
        """\n"""
        """Other tools, such as `mimry_list_adapters`, `mimry_context` and `mimry_history`, """
        """are listed only with `MIMRY_MCP_TOOLS=all` in the server's environment.\n"""
        """\n"""
        """CLI commands (not MCP tools by default):\n"""
        """\n"""
        """- `mimry init`\n"""
        """- `mimry refresh`\n"""
        """- `mimry route "<task>"`\n"""
        """- `mimry brief "<task>" --agent <role>`\n"""
        """- `mimry context "<task>"`\n"""
        """- `mimry semantic "<query>"`\n"""
        """- `mimry explain "<task>"`\n"""
        """- `mimry adapters`\n"""
        """- `mimry history "<what changed>"`\n"""
        """\n"""
        """Rules:\n"""
        """\n"""
        """- Start a task with `mimry_preflight` instead of exploring by grep, and read the"""
        """ files it lists before searching again.\n"""
        """- Use `mimry_symbol` for a function or class by name, `mimry_find` for a topic, and"""
        """ `mimry_impact` before changing a function.\n"""
        """- Use `rg` or `git grep` for literal text, such as an error message or every use of"""
        """ a name before a rename; they list every match.\n"""
        """- The index updates itself before each query; there is no need to reindex.\n"""
        """- Read the context pack preflight names (`context_path` over MCP) before editing.\n"""
        """- Where a result lists `ranges` or `Read first: lines X-Y`, read those lines (for"""
        """ example with an offset and a limit) before the rest of the file.\n"""
        """- Use `mimry_why`, or `mimry explain "<task>"` on the CLI,"""
        """ when a ranking is surprising.\n"""
        """- Use `mimry_path` only as graph evidence; if no path is found, do not invent one.\n"""
        """- Use CLI fallback when MCP is unavailable or the agent host has not loaded the """
        """server.\n"""
    ),
    "feedback.md": (
        """# MIMRY feedback\n"""
        """\n"""
        """Claude Code hooks record session feedback automatically. Where hooks do not run,"""
        """ record what mattered after meaningful verified work, so future rankings improve.\n"""
        """\n"""
        """```bash\n"""
        """mimry feedback --query \"<task>\" \\\n"""
        """  --context <context pack path> \\\n"""
        """  --opened \"<files opened>\" \\\n"""
        """  --changed \"<files changed>\" \\\n"""
        """  --missed \"<important missed files>\" \\\n"""
        """  --ignored \"<unhelpful suggestions>\" \\\n"""
        """  --verification \"<command/result>\" \\\n"""
        """  --outcome passed\n"""
        """```\n"""
        """\n"""
        """Do not paste raw secrets into feedback. MIMRY redacts likely secret values, but """
        """prevention is better.\n"""
        """\n"""
        """## What each signal does\n"""
        """\n"""
        """Feedback only affects later queries that share terms with the recorded task, and """
        """a closer match counts more.\n"""
        """\n"""
        """- `--changed` and `--missed` count fully, whatever the outcome, because they are """
        """facts about the code.\n"""
        """- `--opened` counts 0.4 for a passed task, 0.24 for partial or unknown, and 0.12 for """
        """failed or blocked.\n"""
        """- `--ignored` counts -0.3.\n"""
        """- A file counts once per similar task, with its largest value.\n"""
        """- A positive total moves a file up by half the top score of the query, with the """
        """total capped at 1.0.\n"""
        """- A negative total moves a file down by at most a quarter of the top score, and """
        """never below 1.\n"""
        """- A suggestion that three similar tasks left unused, while those tasks changed or """
        """opened other files, drops 20%, unless a similar task changed, opened or missed it.\n"""
        """\n"""
        """`--outcome` says whether the task succeeded.\n"""
        """Changed and missed files count fully whatever the outcome, and the outcome only """
        """weights files that were opened.\n"""
    ),
    "safety.md": (
        """# MIMRY safety\n"""
        """\n"""
        """Good roots are focused repos, product folders, docs vaults, or curated active-work """
        """folders.\n"""
        """\n"""
        """Bad roots:\n"""
        """\n"""
        """- `/`\n"""
        """- a whole home directory\n"""
        """- `C:\\`\n"""
        """- `C:\\Users\\you`\n"""
        """- system/config/cache folders\n"""
        """- dependency directories such as `node_modules`\n"""
        """\n"""
        """Generated paths such as `.mimry/`, `.mimry/mimry-out/`, `.git/`, and dependency """
        """caches are support artifacts, not source fixes.\n"""
    ),
}
_ALWAYS_ON_MARKER = "## MIMRY"
_HEADING_LINE = re.compile(r"#{1,6} ")


def _home() -> Path:
    return Path.home()


def _hermes_global_path() -> Path:
    if sys.platform == "win32":
        local_appdata = Path(os.environ.get("LOCALAPPDATA") or (_home() / "AppData" / "Local"))
        return local_appdata / "hermes" / "skills" / "mimry" / "SKILL.md"
    return _home() / ".hermes" / "skills" / "mimry" / "SKILL.md"


def _claude_config_dir() -> Path:
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(config_dir) if config_dir else _home() / ".claude"


def _claude_global_path() -> Path:
    return _claude_config_dir() / "skills" / "mimry" / "SKILL.md"


def _codex_config_dir() -> Path:
    # Codex reads its config, skills and hooks from $CODEX_HOME.
    codex_home = os.environ.get("CODEX_HOME")
    return Path(codex_home) if codex_home else _home() / ".codex"


def _codex_global_path() -> Path:
    return _codex_config_dir() / "skills" / "mimry" / "SKILL.md"


def _antigravity_global_path() -> Path:
    return _home() / ".gemini" / "config" / "skills" / "mimry" / "SKILL.md"


def _vscode_user_dir() -> Path:
    # VS Code keeps the user-level mcp.json in its profile folder.
    if sys.platform == "win32":
        appdata = Path(os.environ.get("APPDATA") or (_home() / "AppData" / "Roaming"))
        return appdata / "Code" / "User"
    if sys.platform == "darwin":
        return _home() / "Library" / "Application Support" / "Code" / "User"
    config_home = os.environ.get("XDG_CONFIG_HOME") or (_home() / ".config")
    return Path(config_home) / "Code" / "User"


def _zed_settings_path() -> Path:
    # Zed's paths::config_dir(): RoamingAppData on Windows, the XDG
    # config folder on Linux, ~/.config on macOS.
    if sys.platform == "win32":
        appdata = Path(os.environ.get("APPDATA") or (_home() / "AppData" / "Roaming"))
        return appdata / "Zed" / "settings.json"
    if sys.platform == "darwin":
        return _home() / ".config" / "zed" / "settings.json"
    config_home = os.environ.get("XDG_CONFIG_HOME") or (_home() / ".config")
    return Path(config_home) / "zed" / "settings.json"


def platforms() -> dict[str, MimryPlatform]:
    home = _home()

    def skill(path: str) -> Path:
        return Path(path) / "skills" / "mimry" / "SKILL.md"

    return {
        "claude-code": MimryPlatform(
            key="claude-code",
            label="Claude Code",
            project_path=skill(".claude"),
            global_path=_claude_global_path(),
            always_on_file=Path("CLAUDE.md"),
            hook_path=Path(".claude") / "settings.local.json",
            aliases=("claude", "windows"),
            mcp=McpCli(
                "claude",
                ("mcp", "add", "--scope", "user", "mimry", "--", "{server}"),
                ("mcp", "remove", "--scope", "user", "mimry"),
                status=("mcp", "get", "mimry"),
            ),
        ),
        "codex": MimryPlatform(
            key="codex",
            label="Codex",
            project_path=skill(".codex"),
            global_path=_codex_global_path(),
            always_on_file=Path("AGENTS.md"),
            hook_path=Path(".codex") / "hooks.json",
            mcp=McpCli(
                "codex",
                ("mcp", "add", "mimry", "--", "{server}"),
                ("mcp", "remove", "mimry"),
                status=("mcp", "get", "mimry"),
            ),
        ),
        "opencode": MimryPlatform(
            key="opencode",
            label="OpenCode",
            project_path=skill(".opencode"),
            global_path=home / ".config" / "opencode" / "skills" / "mimry" / "SKILL.md",
            always_on_file=Path("AGENTS.md"),
            mcp=McpJson(
                home / ".config" / "opencode" / "opencode.json",
                "mcp",
                lambda server: {"type": "local", "command": [server], "enabled": True},
            ),
        ),
        "kilo": MimryPlatform(
            key="kilo",
            label="Kilo Code",
            project_path=skill(".kilo"),
            global_path=home / ".config" / "kilo" / "skills" / "mimry" / "SKILL.md",
            always_on_file=Path("AGENTS.md"),
        ),
        "aider": MimryPlatform(
            key="aider",
            label="Aider",
            project_path=Path(".aider") / "mimry" / "SKILL.md",
            global_path=home / ".aider" / "mimry" / "SKILL.md",
            always_on_file=Path("AGENTS.md"),
        ),
        "copilot": MimryPlatform(
            key="copilot",
            label="GitHub Copilot CLI",
            project_path=skill(".copilot"),
            global_path=home / ".copilot" / "skills" / "mimry" / "SKILL.md",
            always_on_file=Path("AGENTS.md"),
            mcp=McpCli(
                "copilot",
                ("mcp", "add", "mimry", "--", "{server}"),
                ("mcp", "remove", "mimry"),
            ),
        ),
        "vscode": MimryPlatform(
            key="vscode",
            label="GitHub Copilot in VS Code",
            project_path=skill(".github"),
            global_path=home / ".copilot" / "skills" / "mimry" / "SKILL.md",
            always_on_file=Path(".github") / "copilot-instructions.md",
            aliases=("copilot-vscode",),
            mcp=McpJson(
                _vscode_user_dir() / "mcp.json",
                "servers",
                lambda server: {"type": "stdio", "command": server, "args": []},
            ),
        ),
        "claw": MimryPlatform(
            key="claw",
            label="OpenClaw",
            project_path=skill(".openclaw"),
            global_path=home / ".openclaw" / "skills" / "mimry" / "SKILL.md",
            always_on_file=Path("AGENTS.md"),
            aliases=("openclaw",),
        ),
        "droid": MimryPlatform(
            key="droid",
            label="Factory Droid",
            project_path=skill(".factory"),
            global_path=home / ".factory" / "skills" / "mimry" / "SKILL.md",
            always_on_file=Path("AGENTS.md"),
            aliases=("factory",),
            mcp=McpCli(
                "droid",
                ("mcp", "add", "mimry", "{server}"),
                ("mcp", "remove", "mimry"),
                splits_command=True,
            ),
        ),
        "trae": MimryPlatform(
            key="trae",
            label="Trae",
            project_path=skill(".trae"),
            global_path=home / ".trae" / "skills" / "mimry" / "SKILL.md",
            always_on_file=Path("AGENTS.md"),
        ),
        "trae-cn": MimryPlatform(
            key="trae-cn",
            label="Trae CN",
            project_path=skill(".trae-cn"),
            global_path=home / ".trae-cn" / "skills" / "mimry" / "SKILL.md",
            always_on_file=Path("AGENTS.md"),
        ),
        "hermes": MimryPlatform(
            key="hermes",
            label="Hermes",
            project_path=skill(".hermes"),
            global_path=_hermes_global_path(),
            always_on_file=Path("AGENTS.md"),
        ),
        "kiro": MimryPlatform(
            key="kiro",
            label="Kiro",
            project_path=skill(".kiro"),
            global_path=home / ".kiro" / "skills" / "mimry" / "SKILL.md",
            always_on_file=Path("AGENTS.md"),
            mcp=McpJson(
                home / ".kiro" / "settings" / "mcp.json",
                "mcpServers",
                lambda server: {"command": server, "args": []},
            ),
        ),
        "cursor": MimryPlatform(
            key="cursor",
            label="Cursor",
            project_path=skill(".cursor"),
            global_path=home / ".cursor" / "skills" / "mimry" / "SKILL.md",
            always_on_file=Path("AGENTS.md"),
            mcp=McpJson(
                home / ".cursor" / "mcp.json",
                "mcpServers",
                lambda server: {"type": "stdio", "command": server, "args": []},
            ),
        ),
        "gemini": MimryPlatform(
            key="gemini",
            label="Gemini CLI",
            project_path=skill(".gemini"),
            global_path=(home / ".agents" / "skills" / "mimry" / "SKILL.md")
            if sys.platform == "win32"
            else home / ".gemini" / "skills" / "mimry" / "SKILL.md",
            always_on_file=Path("GEMINI.md"),
            # Without --scope user, Gemini CLI writes the project's
            # settings.
            mcp=McpCli(
                "gemini",
                ("mcp", "add", "--scope", "user", "mimry", "{server}"),
                ("mcp", "remove", "--scope", "user", "mimry"),
            ),
        ),
        "agents": MimryPlatform(
            key="agents",
            label="Agent Skills",
            project_path=skill(".agents"),
            global_path=home / ".agents" / "skills" / "mimry" / "SKILL.md",
            always_on_file=Path("AGENTS.md"),
            aliases=("skills",),
        ),
        "amp": MimryPlatform(
            key="amp",
            label="Amp",
            project_path=skill(".agents"),
            global_path=home / ".config" / "agents" / "skills" / "mimry" / "SKILL.md",
            always_on_file=Path("AGENTS.md"),
            mcp=McpCli(
                "amp",
                ("mcp", "add", "mimry", "--", "{server}"),
                ("mcp", "remove", "mimry"),
            ),
        ),
        "devin": MimryPlatform(
            key="devin",
            label="Devin",
            project_path=skill(".devin"),
            global_path=home / ".config" / "devin" / "skills" / "mimry" / "SKILL.md",
            always_on_file=Path("AGENTS.md"),
            mcp=McpCli(
                "devin",
                ("mcp", "add", "-s", "user", "mimry", "--", "{server}"),
                ("mcp", "remove", "-s", "user", "mimry"),
            ),
        ),
        "antigravity": MimryPlatform(
            key="antigravity",
            label="Antigravity",
            project_path=skill(".agents"),
            global_path=_antigravity_global_path(),
            always_on_file=Path("AGENTS.md"),
            aliases=("antigravity-windows",),
        ),
        "kimi": MimryPlatform(
            key="kimi",
            label="Kimi",
            project_path=skill(".kimi"),
            global_path=home / ".kimi" / "skills" / "mimry" / "SKILL.md",
            always_on_file=Path("AGENTS.md"),
            mcp=McpCli(
                "kimi",
                ("mcp", "add", "--transport", "stdio", "mimry", "--", "{server}"),
                ("mcp", "remove", "mimry"),
            ),
        ),
        "pi": MimryPlatform(
            key="pi",
            label="Pi Agent",
            project_path=Path(".pi") / "agent" / "skills" / "mimry" / "SKILL.md",
            global_path=home / ".pi" / "agent" / "skills" / "mimry" / "SKILL.md",
            always_on_file=Path("AGENTS.md"),
        ),
        "codebuddy": MimryPlatform(
            key="codebuddy",
            label="CodeBuddy",
            project_path=skill(".codebuddy"),
            global_path=home / ".codebuddy" / "skills" / "mimry" / "SKILL.md",
            always_on_file=Path("AGENTS.md"),
        ),
        # The Cascade docs (docs.devin.ai) confirm AGENTS.md, but do not
        # confirm a Windsurf MCP file, so no MCP entry is written.
        "windsurf": MimryPlatform(
            key="windsurf",
            label="Windsurf",
            project_path=skill(".windsurf"),
            global_path=home / ".codeium" / "windsurf" / "skills" / "mimry" / "SKILL.md",
            always_on_file=Path("AGENTS.md"),
        ),
        # The Cline and Roo Code MCP files are per-extension and not
        # confirmed in their docs, so no MCP entry is written.
        "cline": MimryPlatform(
            key="cline",
            label="Cline",
            project_path=skill(".cline"),
            global_path=home / ".cline" / "skills" / "mimry" / "SKILL.md",
            always_on_file=Path("AGENTS.md"),
        ),
        "roo": MimryPlatform(
            key="roo",
            label="Roo Code",
            project_path=skill(".roo"),
            global_path=home / ".roo" / "skills" / "mimry" / "SKILL.md",
            always_on_file=Path("AGENTS.md"),
            aliases=("roo-code",),
        ),
        # Zed's settings.json usually starts with comments, which the
        # JSON merge refuses; the entry is then printed to paste in.
        "zed": MimryPlatform(
            key="zed",
            label="Zed",
            project_path=skill(".agents"),
            global_path=home / ".agents" / "skills" / "mimry" / "SKILL.md",
            always_on_file=Path("AGENTS.md"),
            mcp=McpJson(
                _zed_settings_path(),
                "context_servers",
                lambda server: {"command": server, "args": []},
            ),
        ),
        "junie": MimryPlatform(
            key="junie",
            label="JetBrains Junie",
            project_path=skill(".junie"),
            global_path=home / ".junie" / "skills" / "mimry" / "SKILL.md",
            always_on_file=Path("AGENTS.md"),
            aliases=("jetbrains",),
            mcp=McpJson(
                home / ".junie" / "mcp" / "mcp.json",
                "mcpServers",
                lambda server: {"command": server, "args": []},
            ),
        ),
        # Grok Build loads skills, but its docs do not confirm an
        # AGENTS.md read or an MCP config, so it gets the skill alone.
        "grok": MimryPlatform(
            key="grok",
            label="Grok Build",
            project_path=skill(".grok"),
            global_path=home / ".grok" / "skills" / "mimry" / "SKILL.md",
        ),
    }


@functools.cache
def project_skill_folders() -> frozenset[str]:
    """Every folder a project-scope install writes a skill into.

    POSIX paths relative to the project root, such as
    ``.claude/skills/mimry``. Read from the platform table, so the
    folders the scanner leaves out cannot drift from the folders the
    installer writes. Project paths do not depend on the home folder,
    so the result is safe to cache.
    """
    return frozenset(cfg.project_path.parent.as_posix() for cfg in platforms().values())


def platform_keys() -> str:
    """Every platform key, for the --platform help text."""
    return ", ".join(sorted(platforms()))


def platform_help() -> str:
    """Keys and aliases for the --platform help."""
    aliases = "; ".join(
        f"{', '.join(cfg.aliases)} for {cfg.key}" for cfg in platforms().values() if cfg.aliases
    )
    return (
        f"Target platform: {platform_keys()}. Aliases: {aliases}. The windows alias is not a"
        " Windows-only mode: claude-code installs the same files on every operating system."
    )


def canonical_platform(name: str) -> str:
    key = _PLATFORM_ALIASES.get(name)
    if not key:
        supported = ", ".join(sorted(_PLATFORM_ALIASES))
        raise SystemExit(f"Unsupported MIMRY platform '{name}'. Supported: {supported}")
    return key


# Accepted everywhere, listed only on Windows.
_WINDOWS_ONLY_ALIASES = frozenset({"windows"})


def _listed_aliases(cfg: MimryPlatform, *, windows: bool) -> tuple[str, ...]:
    if windows:
        return cfg.aliases
    return tuple(alias for alias in cfg.aliases if alias not in _WINDOWS_ONLY_ALIASES)


def platform_table(*, verbose: bool = False) -> str:
    configs = list(platforms().values())
    lines = [ui.paint(f"Supported platforms ({len(configs)})", "bold")]
    width = max(len(cfg.key) for cfg in configs)
    label_width = max(len(cfg.label) for cfg in configs)
    for cfg in configs:
        listed = _listed_aliases(cfg, windows=sys.platform == "win32")
        aliases = f"also: {', '.join(listed)}" if listed else ""
        lines.append(
            (
                f"  {cfg.key.ljust(width)}  {cfg.label.ljust(label_width)}  {ui.faint(aliases)}"
            ).rstrip()
        )
        if verbose:
            lines.append(f"    {'this project'.ljust(12)}  {cfg.project_path.as_posix()}")
            lines.append(f"    {'all projects'.ljust(12)}  {ui.display_path(cfg.global_path)}")
            if cfg.always_on_file:
                lines.append(
                    f"    {'always-on'.ljust(12)}  {cfg.always_on_file.as_posix()} (with"
                    " --project)"
                )
    lines += [
        "",
        (
            "Install with `mimry install --platform <name>`. Add --project to install into this"
            " repo only."
        ),
    ]
    if not verbose:
        lines.append("Use --verbose to see where each platform's skill is written.")
    return "\n".join(lines)


def skill_body(platform_key: str) -> str:
    platform_notes = {
        "claude-code": (
            "Claude Code: use this skill with project `.claude/skills/mimry/` installs."
            " Optional hooks name the `mimry find` command when the agent starts a broad"
            " search, answer a search for a known symbol with its definition and callers,"
            " and stay quiet for other exact-string searches. The hooks also refresh the"
            " index in the background when a session starts and after each file edit."
        ),
        "codex": (
            "Codex: invoke as `$mimry` when command-style skill invocation is available."
            " Optional hooks in `$CODEX_HOME/hooks.json` (user level, the default) or"
            " `.codex/hooks.json` (with --project --hooks) name the `mimry find` command when"
            " the agent starts a broad shell search, answer a search for a known symbol with"
            " its definition and callers, and stay quiet for other exact-string searches."
            " They also give each session MIMRY's rules and a repo map, refresh the index in"
            " the background, and need trust first: run `/hooks` in Codex to review them."
        ),
        "hermes": (
            "Hermes: this skill is installed under `.hermes/skills/mimry/` or the Hermes profile"
            " skills directory. Prefer native MIMRY MCP tools when loaded."
        ),
        "agents": (
            "Agent Skills: generic cross-framework skill install. Use the same MIMRY-first"
            " workflow even when the host has no native hooks."
        ),
        "bundled": (
            "Bundled skill (Claude Code plugin or npx skills): prefer the MIMRY MCP tools when"
            " they are loaded. If the `mimry` command is not installed, run CLI commands as"
            f" `uvx --from mimry=={__version__} mimry <command>`, or install it with"
            " `uv tool install mimry`."
        ),
    }
    # Zed reads the shared ~/.agents/skills folder, so it writes the
    # same file as the generic install.
    platform_notes["zed"] = platform_notes["agents"]
    if platform_key in platform_notes:
        note = platform_notes[platform_key]
    else:
        note = (
            f"{platforms()[platform_key].label}: platform-specific MIMRY skill install using"
            " this host's skill directory convention."
        )
    return f"""---
name: mimry
description: Use local repo memory at the start of every repo task instead of exploring by grep. Run preflight, read context packs, query indexed files/symbols/relationships, explain rankings, and record feedback after verified work. For an exact string already known, rg or git grep is fine.
---

# MIMRY

MIMRY is local repo intelligence for coding agents. It exists to stop blind grep/read loops and give agents a repo map before edits. It is not proof: source files, tests, build output, and user-visible behavior remain final truth.

Platform note: {note}

## Non-negotiable workflow

Use this skill for repo/project work: architecture discovery, debugging, implementation, refactors, audits, reviews, migrations, handoffs, and "where is X?" questions.

Use `mimry symbol "<name>"` for a function or class by name, `mimry symbol "<name>" --source` to read its code with its callers in one call, and `mimry find "<query>"` for a topic. Read the files MIMRY already listed (in your prompt, next to a search result or in a context pack) before searching again. Use `rg` (or the harness's Grep tool, or `git grep` when `rg` is missing) for literal text, such as an error message, a config key, or every use of a name before a rename, because they list every match. Never use plain `grep -r`; it descends into `node_modules`, `.git` and build output.

1. Start with preflight, not broad search:

```bash
mimry preflight "<user task>"
```

If the task already names files, pass them with `--files a.py,b.py`, and the pack shows the files around them.

2. If delegating or handing off, write a focused brief:

```bash
mimry brief "<user task>" --agent <role>
```

3. Read the context pack that preflight names (its path is printed and returned as `context_path`), or the role brief, before editing:

```text
<context pack path>
.mimry/mimry-out/context/brief-<agent>.md
```

4. Open the suggested source/test files directly and verify against real code.
   Where a file lists `Read first: lines X-Y`, read those lines (for example with an offset and a limit) before the rest of the file.

5. Claude Code hooks record session feedback automatically. Where hooks do not run, record it after verified work so future rankings improve:

```bash
mimry feedback --query "<task>" --context <context pack path> --opened "<files opened>" --changed "<files changed>" --verification "<command/result>" --outcome passed
```

## Stale/missing state rules

- If MIMRY is not initialized for an owned repo, run `mimry preflight "<task>"`; it initializes and builds useful local context.
- `preflight`, `context`, `brief`, `route`, `find`, `symbol`, `related`, `semantic`, `explain`, `path`, `why`, `callers` and `callees` reindex first when files changed since the last index, so they never answer from a stale one.
- The index updates itself before each query; there is no need to reindex by hand. `mimry reindex` only moves that work ahead of a query.
- `status` and `doctor` report a stale index; the next query updates it, and `mimry reindex` updates it ahead of time.
- Use `mimry refresh` or `mimry preflight --force-refresh "<task>"` when graph freshness matters more than speed.
- If graph artifacts are stale/missing, say so. Do not invent relationship paths.

## Focused navigation commands

Use focused MIMRY queries before broad grep/repeated file reads:

```bash
mimry context "<task>"
mimry route "<task>"
mimry route "<task>" --json
mimry brief "<task>" --agent <role>
mimry find "<query>"
mimry find "<query>" --semantic
mimry related "<query>"
mimry symbol "<name>"
mimry callers "<name>"
mimry callees "<name>"
mimry impact "<name or path>"
mimry outline "<file>"
mimry history "<what changed>"
mimry explain "<task>"
mimry why <file-or-symbol> --query "<task>"
mimry path "<source>" "<target>"
mimry semantic "<query>"
mimry adapters
```

Prefer precise queries: `auth session refresh expiry` beats `bug`; `Next.js app router loading state` beats `frontend`.

## MCP-first when available

If MCP tools are loaded, prefer them over shell for lookup/context/workflow:

- `mimry_status`
- `mimry_preflight`
- `mimry_find`
- `mimry_related`
- `mimry_symbol`
- `mimry_path`
- `mimry_impact`
- `mimry_why`
- `mimry_feedback`

These are CLI commands, not MCP tools by default: `mimry init`, `mimry refresh`, `mimry route "<task>"`, `mimry brief "<task>" --agent <role>`, `mimry context "<task>"`, `mimry semantic "<query>"`, `mimry explain "<task>"`, `mimry adapters`.

The MCP server lists 9 core tools by default: `mimry_status`, `mimry_preflight`, `mimry_find`, `mimry_related`, `mimry_symbol`, `mimry_path`, `mimry_impact`, `mimry_why` and `mimry_feedback`.
Set `MIMRY_MCP_TOOLS=all` in the server's environment to list every MIMRY tool.
Commands with no tool, such as `mimry callers`, `mimry callees`, `mimry bench`, `mimry doctor`, `mimry report` and `mimry install`, stay CLI-only.

CLI fallback is fine when MCP is unavailable.

To find the commits whose message or changed files match a topic, use `mimry history "<what changed>"`; use `git log -S "<string>"` for an exact string in diffs.

## How to read MIMRY results

Each file in a context pack has a `Why:` line with the evidence behind its rank, strongest first, at most four items:

- `defines find_rows`: the file defines an identifier the task names
- `file name has "search"` or `path has "src"`: a task word is in the file's name or its path
- `has find_rows`: the graph matched these symbols in the file
- `"rank" in 9 places`: a task word appears in that many of the file's symbols or sections
- `imported by hook.py`: the graph links it to another result, and how
- `helped in 2 past tasks like this`: earlier feedback on similar tasks named it
- `similar wording`: a semantic match, a supporting signal only

A file with no evidence falls back to the older phrases, followed by `matched:` and `symbols:` when they apply.

Weak/limited signals include generic content hints, semantic-only matches, stale graph artifacts, and broad docs/plans for code-edit queries. Use `mimry explain`, `mimry why`, or `mimry path` when the ranking is surprising.

## Adapter expectations

Use `mimry adapters` to know what MIMRY can currently understand structurally. Current strengths are code/docs/project metadata, not arbitrary binary media. If an adapter is missing, use MIMRY for path/context narrowing, then inspect source manually.

Known limitation: image pixels are not understood by default yet. Image/media support should be treated as future adapter work unless this install reports an active image adapter.

## Load deeper references when needed

- `references/workflow.md` - task loop and fast path
- `references/commands.md` - CLI command guide
- `references/mcp.md` - MCP tool usage
- `references/feedback.md` - feedback recording
- `references/safety.md` - root/privacy safety

Load references when the task involves MCP, feedback, safety/root choice, stale indexes, or command details.

## Safety and source-truth rules

- Do not point MIMRY at `/`, `C:/`, `C:\\\\`, a whole home directory, dependency caches, or system folders.
- Do not paste raw secrets into feedback. MIMRY redacts likely secret values, but prevention is better.
- Generated paths such as `.mimry/`, `.mimry/mimry-out/`, and `.git/` are support artifacts, not source fixes.
- Never report success from MIMRY output alone. Verify with real source reads and the nearest tests/build/user-visible checks.
"""  # noqa: E501 - Markdown written verbatim; its line breaks are content


def always_on_body() -> str:
    return """## MIMRY

This repository has a MIMRY index: a local map of its files, symbols and how they connect.

- Start a task with `mimry preflight "<task>"` (`mimry_preflight` over MCP) and read the context pack it names, instead of exploring with grep.
- When MIMRY has already listed files, in your prompt, next to a search result or in a context pack, read those first.
- Where it names `Read first: lines X-Y`, read those lines before the rest of the file.
- For a topic or a question, use `mimry find "<query>"`.
- For a function or class by name, use `mimry symbol <name>`; before changing it, run `mimry impact <name>` to see its callers and the tests to run.
- For past changes, use `mimry history "<what changed>"`.
- For literal text, such as an error message, a config key, or every use of a name before a rename, use `rg` or `git grep`: they list every match, which `find` does not. Never use plain `grep -r`.
- To hand work to another agent, run `mimry brief "<task>" --agent <role>` and pass on the brief it writes.
- MIMRY is navigation, not proof: check the source and run the nearest test before relying on it.
- The index updates itself before each query; there is no need to reindex.
- Without the Claude Code hooks, record what helped with `mimry feedback` after verified work.
"""  # noqa: E501 - Markdown written verbatim; its line breaks are content


def _atomic_write(path: Path, content: str, *, newline: str | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(content, encoding="utf-8", newline=newline)
        replace_path(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def _remove_tree(path: Path, *, attempts: int = 12, delay: float = 0.05) -> None:
    """``shutil.rmtree`` that rides out Windows' transient sharing
    violations, like ``replace_path``."""
    for attempt in range(attempts):
        try:
            shutil.rmtree(path)
            return
        except FileNotFoundError:
            return
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(delay * (attempt + 1))


def _install_references(skill_dir: Path) -> None:
    refs = skill_dir / "references"
    staged = skill_dir / "references.tmp"
    old = skill_dir / "references.old"
    for leftover in (staged, old):
        _remove_tree(leftover)
    staged.mkdir(parents=True, exist_ok=True)
    for name, content in _REFERENCES.items():
        _atomic_write(staged / name, content)
    # Move the old tree aside instead of deleting it first: on Windows
    # a scanner or an agent reading a file can block deletion for a
    # moment, and the next install removes a leftover references.old.
    if refs.exists():
        replace_path(refs, old)
    replace_path(staged, refs)
    try:
        _remove_tree(old)
    except OSError:
        pass


def _section_bounds(lines: list[str], marker: str) -> tuple[int, int] | None:
    """Line indexes of a section: the marker line to the next heading of
    any level.

    MIMRY's always-on block holds no heading after its own, so a heading
    that follows it belongs to the user. The section runs to the end of
    the file when no heading follows.
    """
    start = next((i for i, line in enumerate(lines) if line.strip() == marker), None)
    if start is None:
        return None
    for i in range(start + 1, len(lines)):
        if _HEADING_LINE.match(lines[i]):
            return start, i
    return start, len(lines)


def _replace_or_append_section(content: str, marker: str, section: str) -> str:
    lines = content.splitlines()
    bounds = _section_bounds(lines, marker)
    if bounds is None:
        prefix = content.rstrip()
        return (prefix + "\n\n" if prefix else "") + section.rstrip() + "\n"
    start, end = bounds
    new_lines = lines[:start] + section.rstrip().splitlines() + lines[end:]
    return "\n".join(new_lines).rstrip() + "\n"


def _install_always_on(root: Path, cfg: MimryPlatform, dry_run: bool) -> Path | None:
    if cfg.always_on_file is None:
        return None
    dst = (root / cfg.always_on_file).resolve()
    if dry_run:
        return dst
    content = dst.read_text(encoding="utf-8") if dst.exists() else ""
    _atomic_write(dst, _replace_or_append_section(content, _ALWAYS_ON_MARKER, always_on_body()))
    return dst


def _has_always_on(root: Path, cfg: MimryPlatform) -> bool:
    path = root / cfg.always_on_file if cfg.always_on_file else None
    text = _read_text_or_none(path) if path else None
    return text is not None and _ALWAYS_ON_MARKER in text


def _always_on_current(root: Path, cfg: MimryPlatform) -> bool:
    """True when the MIMRY section equals what this MIMRY writes."""
    text = _read_text_or_none(root / cfg.always_on_file) if cfg.always_on_file else None
    if text is None:
        return False
    lines = text.splitlines()
    bounds = _section_bounds(lines, _ALWAYS_ON_MARKER)
    if bounds is None:
        return False
    start, end = bounds
    return _same_text("\n".join(lines[start:end]), always_on_body())


def hook_table(platform_key: str) -> dict[str, list[tuple[str, str, bool]]]:
    """Each MIMRY hook event -> a list of (matcher, subcommand, async).

    The reminder runs before search tools. The refresh runs in the
    background when a session starts and after each file edit, so the
    index is current before the agent's next query. After a compaction
    the restore runs in the foreground: only a foreground hook can add
    context. The session note (#657) runs in the foreground on every
    session start, so the rules and the repo map always reach it. The
    installed hooks and the Claude Code plugin's hooks.json
    are both built from this table, so they cannot drift apart.
    """
    if platform_key == "codex":
        search, edit = "Bash", "apply_patch|Edit|Write"
    else:
        # Grep and Glob are Claude Code's search tools; Bash covers
        # shelled-out grep/rg. PowerShell (Windows) is matched only so
        # its mimry queries are logged. Read gets only the outline of a
        # large file, never the search reminder. MIMRY's own MCP query
        # tools are matched too, so the hook logs their query with the
        # session. A matcher with regex characters is tested unanchored,
        # hence the anchors.
        search = f"^(?:Bash|PowerShell|Glob|Grep|Read|{MCP_QUERY_NAME})$"
        edit = "Edit|Write|MultiEdit|NotebookEdit"
    # Codex adds "fork" to the session note's starts (its docs list it).
    session_matcher = (
        "startup|resume|clear|compact|fork"
        if platform_key == "codex"
        else "startup|resume|clear|compact"
    )
    return {
        # Status checks every event and matcher, so an install from
        # before the refresh, restore and turn-end hooks needs repair.
        "PreToolUse": [(search, "hook-check", False)],
        "SessionStart": [
            ("startup|resume", "hook-refresh", True),
            ("compact", "hook-compact", False),
            # Foreground, so the rules and map reach each start (#657).
            (session_matcher, "hook-session", False),
        ],
        "PostToolUse": [(edit, "hook-refresh", True)],
        # The turn-end mark closes the session's feedback window.
        "Stop": [("", "hook-stop", True)],
        # Foreground: only then does its note reach the subagent.
        "SubagentStart": [("", "hook-subagent", False)],
    }


# The opt-in prompt hook is not in hook_table: status does not require
# it, and the plugin does not ship it. It runs in the foreground, so its
# note reaches the prompt.
PROMPT_HOOK_EVENT = "UserPromptSubmit"
PROMPT_HOOK_SUB = "hook-prompt"


def _event_entries(hooks: dict, event: str) -> list:
    """Entries under an event, or [] when the value is not a list."""
    entries = hooks.get(event)
    return entries if isinstance(entries, list) else []


def _read_hooks_file(path: Path) -> dict:
    """The hooks file as a dict, or {} when it is missing.

    Raises OSError or ValueError when the file cannot be read, is not a
    JSON object, or has a "hooks" value that is not an object.
    """
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("hooks", {}), dict):
        raise ValueError('expected a JSON object with a "hooks" object')
    return data


def _hooks_problem(root: Path, cfg: MimryPlatform) -> str | None:
    """Why the hooks file cannot be merged, or None when it can."""
    if cfg.key not in {"claude-code", "codex"} or cfg.hook_path is None:
        return None
    dst = (root / cfg.hook_path).resolve()
    try:
        _read_hooks_file(dst)
    except (OSError, ValueError) as exc:
        return f"could not read {_shown(dst, root, True)}: {exc}"
    return None


def _matcher_of(entry: object) -> str:
    """The matcher of a hook group, or "" when it has none (Stop)."""
    matcher = entry.get("matcher") if isinstance(entry, dict) else None
    return matcher if isinstance(matcher, str) else ""


def _has_hook(root: Path, cfg: MimryPlatform) -> bool | None:
    """True when every MIMRY hook event is present; None when the hooks
    file cannot be read."""
    path = root / cfg.hook_path if cfg.hook_path else None
    if not (path and path.exists()):
        return False
    try:
        hooks = _read_hooks_file(path).get("hooks", {})
    except (OSError, ValueError):
        return None
    # A row also needs its matcher: an install from before a matcher
    # changed has the subcommand but not the row that now runs it.
    return all(
        any(
            _is_mimry_hook(entry) and sub in str(entry).lower() and (_matcher_of(entry) == matcher)
            for entry in _event_entries(hooks, event)
        )
        for event, rows in hook_table(cfg.key).items()
        for matcher, sub, _ in rows
    )


# The hooks file at user level, in the agent's config folder: Claude
# Code's settings.json and Codex's hooks.json.
_USER_HOOK_FILES = {"claude-code": Path("settings.json"), "codex": Path("hooks.json")}


def _user_level_hooks(key: str) -> bool:
    """True when this platform has user-level hooks."""
    return key in _USER_HOOK_FILES


def _default_hooks(key: str, project: bool) -> bool:
    """True when an install adds this platform's hooks by default.

    Claude Code's hooks are on in both scopes. Codex's are on at user
    level only; in a project they stay opt-in with --hooks.
    """
    return key == "claude-code" or (key == "codex" and not project)


def _hook_scope(root: Path, cfg: MimryPlatform, project: bool) -> tuple[Path, MimryPlatform]:
    """The folder and platform whose hooks file one scope uses.

    The user scope is the agent's config folder and its user hooks
    file, so the functions that take a root and a platform work on it
    as they do on a project. Only call it for a platform with
    user-level hooks.
    """
    if project:
        return root, cfg
    config_dir = _claude_config_dir() if cfg.key == "claude-code" else _codex_config_dir()
    return config_dir.resolve(), replace(cfg, hook_path=_USER_HOOK_FILES[cfg.key])


def _legacy_hooks_file(root: Path, cfg: MimryPlatform) -> Path | None:
    """The settings file MIMRY used for hooks before the hooks file.

    None when the agent never had one, and for user-level hooks, which
    never lived anywhere else.
    """
    if cfg.hook_path == _USER_HOOK_FILES.get(cfg.key):
        return None
    legacy = _LEGACY_HOOK_PATHS.get(cfg.key)
    return (root / legacy).resolve() if legacy else None


def _hook_files(root: Path, cfg: MimryPlatform) -> list[Path]:
    """Every file MIMRY may hold hooks in.

    The hooks file first, then the legacy file.
    """
    if cfg.hook_path is None:
        return []
    legacy = _legacy_hooks_file(root, cfg)
    return [(root / cfg.hook_path).resolve(), *([legacy] if legacy else [])]


def _has_mimry_hooks_at(path: Path) -> bool | None:
    """True when the hooks file at path holds a MIMRY entry, under any
    event; None when it cannot be read."""
    if not path.exists():
        return False
    try:
        hooks = _read_hooks_file(path).get("hooks", {})
    except (OSError, ValueError):
        return None
    return any(_is_mimry_hook(entry) for event in hooks for entry in _event_entries(hooks, event))


def _has_any_hook(root: Path, cfg: MimryPlatform) -> bool | None:
    """True when any MIMRY hook entry is present, under any event and in
    either file; None when a file cannot be read.

    Unlike _has_hook this also sees older or partial installs, so the
    uninstall hint can point at --hooks for them.
    """
    found = [_has_mimry_hooks_at(path) for path in _hook_files(root, cfg)]
    if True in found:
        return True
    return None if None in found else False


def _remove_always_on(
    root: Path, cfg: MimryPlatform, created: frozenset[Path] = frozenset()
) -> Path | None:
    """Take MIMRY's always-on section out of the file.

    The file goes only when MIMRY created it and nothing else is left.
    """
    if cfg.always_on_file is None:
        return None
    dst = (root / cfg.always_on_file).resolve()
    text = _read_text_or_none(dst)
    if text is None or _section_bounds(text.splitlines(), _ALWAYS_ON_MARKER) is None:
        return None
    cleaned = _replace_or_append_section(text, _ALWAYS_ON_MARKER, "").strip()
    if not cleaned and dst in created:
        dst.unlink()
    else:
        _atomic_write(dst, cleaned + "\n" if cleaned else "")
    return dst


def _settings_line(path: Path, root: Path, project: bool, what: str) -> str:
    """What uninstall did to one file: deleted it, or cut MIMRY out."""
    shown = _shown(path, root, project)
    return f"Removed {shown}" if not path.exists() else f"Removed MIMRY's {what} from {shown}"


# uv's cache buckets for the environments `uvx` and `uv run --with` make
# (checked against uv 0.11 on Windows, where `uv cache dir` is
# %LOCALAPPDATA%\uv\cache). uv may delete them at any time.
_THROWAWAY_ENV_BUCKETS = frozenset({"archive-v0", "builds-v0"})


def _in_throwaway_env() -> bool:
    """True when the running interpreter sits in a uv cache environment.

    The script beside such an interpreter can vanish with the cache, so
    PATH is preferred there.
    """
    return any(part in _THROWAWAY_ENV_BUCKETS for part in Path(sys.executable).parts)


def _script_beside_interpreter(name: str) -> str | None:
    scripts_dir = Path(sys.executable).parent
    for suffix in (".exe", ""):
        candidate = scripts_dir / (name + suffix)
        if candidate.exists():
            return str(candidate)
    return None


@functools.cache
def _path_mimry_version() -> str | None:
    """The version the mimry on PATH reports, or None when unreadable.

    Runs `mimry --version` once per process. Any failure counts as
    unknown, and the caller then uses this install's script.
    """
    path = which("mimry")
    if path is None:
        return None
    try:
        done = subprocess.run(
            [path, "--version"], capture_output=True, encoding="utf-8", errors="replace", timeout=5
        )
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.fullmatch(r"mimry (\S+)\s*", done.stdout) if done.returncode == 0 else None
    return match.group(1) if match else None


def _resolve_executable(name: str) -> str:
    """The `name` script to register.

    PATH's copy when it is the same file, when the running interpreter
    is a throwaway env, or when PATH's mimry is the same version as this
    install. A uv tool's trampoline is another file from the tool env's
    script but runs the same mimry, so it counts. Otherwise the script
    beside the running interpreter, so the install registers its own
    version. Then the bare name.
    """
    found = which(name)
    beside = _script_beside_interpreter(name)
    if beside is None:
        return found or name
    if found is None:
        return beside
    # Keep PATH's copy: a throwaway script vanishes with the uv cache.
    if _same_file(found, beside) or _in_throwaway_env():
        return found
    if _path_mimry_version() == __version__:
        return found
    return beside


def _refuse_throwaway_path_mismatch() -> None:
    """Refuse a throwaway install when PATH's mimry is another version.

    The throwaway script vanishes with the uv cache, so hooks and the
    MCP server would run PATH's copy. Another version there can fail,
    or be unable to run at all, so nothing is written.
    """
    on_path = which("mimry")
    if on_path is None or not _in_throwaway_env():
        return
    path_version = _path_mimry_version()
    if path_version == __version__:
        return
    raise SystemExit(
        ui.error_text(
            f"`mimry` on PATH is {path_version or 'an unknown version'} ({on_path}),"
            f" but this install is {__version__} from a uv throwaway env",
            "Hooks and the MCP server would run the copy on PATH, so nothing was installed.",
            "Upgrade the one on PATH: `uv tool upgrade mimry` or `pipx upgrade mimry`.",
            "Or put this version on PATH with `uv tool install mimry`.",
        )
    )


def _warn_if_path_differs() -> None:
    """Warn when the mimry on PATH is not this install's, naming both.

    Hooks and the MCP server then run this install, not the one a shell
    finds first. Both versions are shown, so the mismatch is visible.
    A throwaway env registers PATH's copy, so it never warns here.
    """
    on_path = which("mimry")
    own = _resolve_mimry_exe()
    if on_path and not _same_file(on_path, own):
        path_version = _path_mimry_version() or "an unknown version"
        ui.warn(
            f"`mimry` on PATH is {path_version} ({on_path}); hooks and the MCP server"
            f" use this install, {__version__} ({own})"
        )


def _resolve_mimry_exe() -> str:
    return _resolve_executable("mimry")


def _posix_executable() -> str:
    """The mimry executable, quoted for hosts that run POSIX sh or
    Bash."""
    executable = _resolve_mimry_exe()
    windows_absolute = PureWindowsPath(executable).is_absolute()
    if windows_absolute:
        executable = executable.replace("\\", "/")
    quoted = shlex.quote(executable)
    if windows_absolute and quoted == executable:
        quoted = f"'{executable}'"
    return quoted


def _same_file(first: str, second: str) -> bool:
    """True when two paths name the same file.

    The comparison ignores case on Windows, where normcase lowercases.
    """
    return os.path.normcase(str(Path(first).resolve())) == os.path.normcase(
        str(Path(second).resolve())
    )


def _hook_executable() -> str:
    """What the hook commands run.

    Bare `mimry` when PATH resolves to this install's mimry, so a hooks
    file committed for a team works on any machine with mimry on PATH.
    Otherwise this install's own path, which only works here.
    """
    on_path = shutil.which("mimry")
    if on_path and _same_file(on_path, _resolve_mimry_exe()):
        return "mimry"
    return _posix_executable()


def _hook_command(subcommand: str = "hook-check") -> str:
    """Build a command for hook hosts that run it with POSIX Bash."""
    return f"{_hook_executable()} {subcommand}"


def _mimry_hook_entries(cfg: MimryPlatform, prompt: bool = False) -> dict[str, list[dict]]:
    """The MIMRY entries for each hook event, keyed by event name.

    ``prompt`` adds the opt-in prompt hook, on Claude Code only.
    """
    entries: dict[str, list[dict]] = {}
    for event, rows in hook_table(cfg.key).items():
        groups = []
        for matcher, sub, background in rows:
            handler = {"type": "command", "command": _hook_command(sub)}
            if background:
                handler["async"] = True
            group: dict = {"matcher": matcher} if matcher else {}
            groups.append({**group, "hooks": [handler]})
        entries[event] = groups
    if prompt and cfg.key == "claude-code":
        handler = {"type": "command", "command": _hook_command(PROMPT_HOOK_SUB)}
        entries[PROMPT_HOOK_EVENT] = [{"hooks": [handler]}]
    return entries


def _run_agent_cli(binary: str, args: list[str]) -> tuple[int, str]:
    """Run an agent CLI and return (returncode, output_line)."""
    try:
        result = subprocess.run(
            [binary, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=120,
            check=False,
        )
        return (result.returncode, (result.stderr or result.stdout).strip())
    except (OSError, subprocess.TimeoutExpired) as exc:
        return (1, str(exc))


def _mcp_disabled(no_mcp: bool) -> bool:
    return no_mcp or bool(os.environ.get("MIMRY_NO_MCP_REGISTRATION"))


def _mcp_snippet(server: str) -> str:
    return json.dumps({"mcpServers": {"mimry": {"command": server}}}, indent=2)


def _mcp_args(args: tuple[str, ...], server: str) -> list[str]:
    return [server if arg == "{server}" else arg for arg in args]


def _read_json_config(path: Path) -> dict | None:
    """Read a JSON config file.

    Returns {} if missing, None if broken.
    """
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (json.JSONDecodeError, ValueError):
        return None


def _merged_hooks_text(dst: Path, cfg: MimryPlatform, prompt: bool = False) -> str:
    """The hooks file with MIMRY's entries set, everything else kept.

    The prompt hook is set only when ``prompt`` is true, and removed
    otherwise, since the entries follow the flags of this install.
    """
    existing = _read_hooks_file(dst)
    hooks = existing.setdefault("hooks", {})
    entries = _mimry_hook_entries(cfg, prompt=prompt)
    for event in dict.fromkeys([*entries, PROMPT_HOOK_EVENT]):
        groups = entries.get(event, [])
        current = _event_entries(hooks, event)
        # Replace, never append: a reinstall must not duplicate entries.
        kept = [h for h in current if not _is_mimry_hook(h)]
        if not groups and len(kept) == len(current):
            continue  # no MIMRY entry here, so the event is left alone
        if kept or groups:
            hooks[event] = [*kept, *groups]
        else:
            del hooks[event]
    return json.dumps(existing, indent=2) + "\n"


def _has_prompt_hook_at(path: Path) -> bool:
    """True when the hooks file at path names the opt-in prompt hook."""
    if not path.exists():
        return False
    try:
        hooks = _read_hooks_file(path).get("hooks", {})
    except (OSError, ValueError):
        return False
    return any(
        _is_mimry_hook(entry) and PROMPT_HOOK_SUB in str(entry).lower()
        for entry in _event_entries(hooks, PROMPT_HOOK_EVENT)
    )


def _has_prompt_hook(root: Path, cfg: MimryPlatform) -> bool:
    """True when the hooks file names the opt-in prompt hook."""
    return cfg.hook_path is not None and _has_prompt_hook_at(root / cfg.hook_path)


def _hook_repair_flags(root: Path, cfg: MimryPlatform) -> str:
    """The flags that complete a partial hook table.

    --prompt-hook is kept when the install has it. Without it the repair
    would drop the prompt hook, since the flag sets whether it is there.
    """
    return " --hooks --prompt-hook" if _has_prompt_hook(root, cfg) else " --hooks"


def _hooks_current(root: Path, cfg: MimryPlatform, prompt: bool = False) -> bool:
    """True when rewriting the hooks file would change nothing."""
    dst = (root / cfg.hook_path).resolve()
    return _read_text_or_none(dst) == _merged_hooks_text(dst, cfg, prompt=prompt)


def _install_hooks(
    root: Path, cfg: MimryPlatform, dry_run: bool = False, prompt: bool = False
) -> Path | None:
    if cfg.key not in {"claude-code", "codex"} or cfg.hook_path is None:
        return None
    dst = (root / cfg.hook_path).resolve()
    if dry_run:
        return dst
    _atomic_write(dst, _merged_hooks_text(dst, cfg, prompt=prompt))
    return dst


_HOOK_SUBCOMMANDS = frozenset(
    {
        "hook-check",
        "hook-refresh",
        "hook-compact",
        "hook-prompt",
        "hook-stop",
        "hook-subagent",
        "hook-session",
    }
)


def _is_mimry_hook(entry: object) -> bool:
    """True when a hooks entry runs one of MIMRY's own hook subcommands.

    The command must be exactly a mimry invocation, so a user hook such
    as ``echo hook-check-notes`` is never taken for MIMRY's (#671). The
    executable may be quoted or a full path, as ``mimry.EXE`` on
    Windows, and the plugin's ``uvx`` and ``uv tool run`` forms count
    too.
    """
    if not isinstance(entry, dict):
        return False
    handlers = entry.get("hooks")
    if not isinstance(handlers, list):
        handlers = [entry]
    return any(_is_mimry_command(handler) for handler in handlers)


def _is_mimry_command(handler: object) -> bool:
    if not isinstance(handler, dict) or not isinstance(handler.get("command"), str):
        return False
    args = handler.get("args")
    if isinstance(args, list) and all(isinstance(arg, str) for arg in args):
        return _is_mimry_words([handler["command"], *args])
    # POSIX splitting reads the form MIMRY writes, quoted with
    # shlex.quote (#671). The legacy unquoted Windows path only splits
    # without POSIX escapes, where backslashes are kept.
    forms = []
    for posix in (True, False):
        try:
            forms.append(shlex.split(handler["command"], posix=posix))
        except ValueError:
            continue
    return any(_is_mimry_words([word.strip("'\"") for word in words]) for words in forms)


def _is_mimry_words(words: list[str]) -> bool:
    if len(words) < 2 or words[-1] not in _HOOK_SUBCOMMANDS:
        return False
    if _tool_name(words[0]) == "mimry":
        return len(words) == 2
    is_runner = words[0] == "uvx" or words[:3] == ["uv", "tool", "run"]
    return is_runner and _tool_name(words[-2]) == "mimry"


def _tool_name(word: str) -> str:
    """The lowercase name of an executable, without a .exe suffix."""
    return re.split(r"[\\/]", word)[-1].lower().removesuffix(".exe")


def _move_legacy_hooks(
    root: Path, cfg: MimryPlatform, created: frozenset[Path], prompt: bool | None = None
) -> list[Path]:
    """Move MIMRY's hook entries from the legacy settings file into the
    hooks file, keeping every other key and hook in both.

    The prompt hook follows ``prompt`` when it is given, and otherwise
    stays when either file has it. Returns the files that changed.
    """
    legacy = _legacy_hooks_file(root, cfg)
    if legacy is None or _has_mimry_hooks_at(legacy) is not True:
        return []
    if prompt is None:
        prompt = _has_prompt_hook(root, cfg) or _has_prompt_hook_at(legacy)
    changed = [_install_hooks(root, cfg, prompt=prompt)]
    removed = _remove_hooks_from(legacy, root, created)
    return [*changed, *([removed] if removed else [])]


def _remove_hooks(
    root: Path, cfg: MimryPlatform, created: frozenset[Path] = frozenset()
) -> list[Path]:
    """Take MIMRY's hook entries out of every hooks file. Each file goes
    only when MIMRY created it and nothing else is left. Returns the
    files that changed."""
    removed = [_remove_hooks_from(path, root, created) for path in _hook_files(root, cfg)]
    return [path for path in removed if path]


def _remove_hooks_from(
    dst: Path, root: Path, created: frozenset[Path] = frozenset()
) -> Path | None:
    """Take MIMRY's hook entries out of one hooks file.

    The file goes only when MIMRY created it and nothing else is left.
    """
    if not dst.exists():
        return None
    try:
        existing = _read_hooks_file(dst)
    except (OSError, ValueError) as exc:
        ui.warn(f"Skipped the MIMRY hooks: could not read {_shown(dst, root, True)}: {exc}")
        return None
    hooks = existing.get("hooks", {})
    changed = False
    for event, entries in list(hooks.items()):
        if not isinstance(entries, list):
            continue  # hand-edited value; leave it alone
        kept = [h for h in entries if not _is_mimry_hook(h)]
        if len(kept) == len(entries):
            continue
        changed = True
        if kept:
            hooks[event] = kept
        else:
            del hooks[event]
    if not changed:
        return None
    if not hooks:
        existing.pop("hooks")
    if not existing and dst in created:
        dst.unlink()
    else:
        _atomic_write(dst, json.dumps(existing, indent=2) + "\n")
    return dst


def _holds_only_mimry_hooks(path: Path) -> bool:
    """True when the hooks file holds only MIMRY's entries."""
    try:
        data = _read_hooks_file(path)
    except (OSError, ValueError):
        return False
    hooks = data.get("hooks")
    return (
        set(data) <= {"hooks"}
        and isinstance(hooks, dict)
        and bool(hooks)
        and all(
            isinstance(entries, list) and all(_is_mimry_hook(entry) for entry in entries)
            for entries in hooks.values()
        )
    )


def _set_git_exclude(root: Path, line: str, *, add: bool) -> bool:
    """Add or remove one line in the repository's exclude file.

    Git finds that file itself, so this works in linked worktrees too.
    Returns False outside a repository, where nothing is written. The
    file's other lines and line endings stay as they are.
    """
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--git-path", "info/exclude"],
            cwd=root,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except OSError:
        return False
    if res.returncode != 0 or not res.stdout.strip():
        return False
    path = root / res.stdout.strip()
    text = _read_text_or_none(path) or ""
    if add:
        if line not in {existing.strip() for existing in text.splitlines()}:
            newline = "\r\n" if "\r\n" in text else "\n"
            lead = "" if not text or text.endswith("\n") else newline
            _atomic_write(path, text + lead + line + newline, newline="")
        return True
    lines = text.splitlines(keepends=True)
    kept = [existing for existing in lines if existing.strip() != line]
    if len(kept) != len(lines):
        _atomic_write(path, "".join(kept), newline="")
    return True


def _drop_hooks_exclude(root: Path, cfg: MimryPlatform, removed: list[Path]) -> None:
    """Take the Git exclude line back out once uninstall removed the
    hooks file it covers."""
    if cfg.hook_path is None or cfg.key in _LOCAL_HOOK_KEYS:
        return
    dst = (root / cfg.hook_path).resolve()
    if dst in removed and not dst.exists():
        _set_git_exclude(root, "/" + cfg.hook_path.as_posix(), add=False)


def _exclude_hooks_file(root: Path, cfg: MimryPlatform, created: frozenset[Path]) -> bool:
    """Keep a hooks file MIMRY alone made out of Git, for an agent with
    no per-machine hooks file. A file the user added to, or one MIMRY
    did not create, is never excluded. Returns True when it was."""
    if cfg.hook_path is None or cfg.key in _LOCAL_HOOK_KEYS:
        return False
    dst = (root / cfg.hook_path).resolve()
    if dst not in created or not dst.exists() or not _holds_only_mimry_hooks(dst):
        return False
    return _set_git_exclude(root, "/" + cfg.hook_path.as_posix(), add=True)


def _mcp_by_hand(cfg: MimryPlatform, data: dict | None) -> bool:
    """True when MIMRY cannot write this platform's MCP entry itself.

    That is a config file it cannot parse, or one a .jsonc sibling
    shadows. The user then pastes the entry in by hand.
    """
    if not isinstance(cfg.mcp, McpJson):
        return False
    path = cfg.mcp.path
    key = cfg.mcp.key
    return (
        data is None
        or path.with_suffix(".jsonc").exists()
        or (key in data and not isinstance(data[key], dict))
    )


def register_mcp(cfg: MimryPlatform, *, dry_run: bool) -> None:
    """Register the MIMRY MCP server with the agent.

    Prints its own lines with ui.
    """
    if cfg.key in _NO_MCP:
        ui.detail(f"{cfg.label} has no MCP support; the skill covers it")
        return
    server = _resolve_executable("mimry-mcp")
    if cfg.mcp is None:
        ui.detail(f"To give {cfg.label} MIMRY's tools, add this MCP server in its settings:")
        print(_mcp_snippet(server))
        return
    if isinstance(cfg.mcp, McpCli):
        cli = cfg.mcp
        has_space = any(char.isspace() for char in server)
        shown = f'"{server}"' if has_space else server
        command_text = " ".join([cli.binary, *_mcp_args(cli.add, shown)])
        if cli.splits_command and has_space:
            ui.detail(f"To give {cfg.label} MIMRY's tools, add this MCP server in its settings:")
            print(_mcp_snippet(server))
            return
        binary = shutil.which(cli.binary)
        if binary is None:
            ui.detail(
                f"`{cli.binary}` was not found; to give {cfg.label} MIMRY's tools, run:"
                f" {command_text}"
            )
            return
        if dry_run:
            ui.detail(f"Would register the MIMRY MCP server: {command_text}")
            return
        _run_agent_cli(binary, list(cli.remove))
        code, output = _run_agent_cli(binary, _mcp_args(cli.add, server))
        if code == 0:
            ui.detail(f"Registered the MIMRY MCP server with {cfg.label}")
        else:
            last_line = output.split("\n")[-1] if output else ""
            ui.warn(f"Could not register the MIMRY MCP server with {cfg.label}: {last_line}")
            ui.detail(f"Run it yourself: {command_text}")
    elif isinstance(cfg.mcp, McpJson):
        path = cfg.mcp.path
        key = cfg.mcp.key
        data = _read_json_config(path)
        if _mcp_by_hand(cfg, data):
            ui.detail(f"To give {cfg.label} MIMRY's tools, add this MCP server in its settings:")
            entry_shape = {key: {"mimry": cfg.mcp.entry(server)}}
            print(json.dumps(entry_shape, indent=2))
            ui.detail(f"Add it to {ui.display_path(path)}")
            return
        if dry_run:
            ui.detail(f"Would add the MIMRY MCP server to {ui.display_path(path)}")
            return
        data.setdefault(key, {})["mimry"] = cfg.mcp.entry(server)
        try:
            _atomic_write(path, json.dumps(data, indent=2) + "\n")
        except OSError as exc:
            ui.warn(f"Could not register the MIMRY MCP server in {ui.display_path(path)}: {exc}")
            ui.detail(f"To give {cfg.label} MIMRY's tools, add this MCP server in its settings:")
            print(json.dumps({key: {"mimry": cfg.mcp.entry(server)}}, indent=2))
            return
        ui.detail(f"Registered the MIMRY MCP server in {ui.display_path(path)}")


def unregister_mcp(cfg: MimryPlatform) -> bool:
    """Unregister the MIMRY MCP server.

    Returns True when something was removed.
    """
    if cfg.mcp is None or cfg.key in _NO_MCP:
        return False
    if isinstance(cfg.mcp, McpCli):
        cli = cfg.mcp
        binary = shutil.which(cli.binary)
        if binary is None:
            return False
        code, _ = _run_agent_cli(binary, list(cli.remove))
        return code == 0
    elif isinstance(cfg.mcp, McpJson):
        path = cfg.mcp.path
        key = cfg.mcp.key
        data = _read_json_config(path)
        if not (isinstance(data, dict) and isinstance(data.get(key), dict)):
            return False
        if "mimry" not in data[key]:
            return False
        del data[key]["mimry"]
        if not data[key]:
            del data[key]
        _atomic_write(path, json.dumps(data, indent=2) + "\n")
        return True
    return False


def mcp_registered(cfg: MimryPlatform) -> bool | None:
    """Check if MCP is registered.

    Returns None if cannot check cheaply.
    """
    if cfg.mcp is None or cfg.key in _NO_MCP:
        return None
    if isinstance(cfg.mcp, McpCli):
        cli = cfg.mcp
        if cli.status is None:
            return None
        binary = shutil.which(cli.binary)
        if binary is None:
            return None
        code, _ = _run_agent_cli(binary, list(cli.status))
        return code == 0
    elif isinstance(cfg.mcp, McpJson):
        path = cfg.mcp.path
        key = cfg.mcp.key
        data = _read_json_config(path)
        return isinstance(data, dict) and isinstance(data.get(key), dict) and "mimry" in data[key]
    return None


def _scope(project: bool) -> str:
    return "this project" if project else "all projects"


def _shown(path: Path, root: Path, project: bool) -> str:
    return ui.display_path(path, root if project else None)


def _read_text_or_none(path: Path) -> str | None:
    """The file text, or None when it is missing or not UTF-8."""
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _same_text(actual: str, expected: str) -> bool:
    """Equal after CRLF -> LF and trailing whitespace is stripped.

    Git on Windows can check a committed skill out with CRLF.
    """
    return actual.replace("\r\n", "\n").rstrip() == expected.replace("\r\n", "\n").rstrip()


def _is_current(path: Path, expected: str) -> bool:
    text = _read_text_or_none(path)
    return text is not None and _same_text(text, expected)


def _status_row(
    state: bool | None, label: str, ok_text: str, missing_text: str
) -> tuple[str, str, str]:
    """One --status table row.

    A None state is an optional extra that is not added: a neutral row.
    """
    if state is None:
        return ui.paint(ui.symbol("dot"), "dim"), label, missing_text
    style = "ok" if state else "fail"
    return ui.paint(ui.symbol(style), style), label, ok_text if state else missing_text


def install_status(platform_name: str, *, project: bool, root: Path) -> dict[str, bool]:
    """Print the install health table; return the checks.

    The exit code is in install_status_with_code.
    """
    return install_status_with_code(platform_name, project=project, root=root)[0]


def install_status_with_code(
    platform_name: str, *, project: bool, root: Path
) -> tuple[dict[str, bool], int]:
    """Print the install health table; return the checks and exit code.

    0: installed and up to date.
    1: the skill is not installed.
    2: installed but needs repair.
    """
    key = canonical_platform(platform_name)
    cfg = platforms()[key]
    root = root.resolve()
    dst = (root / cfg.project_path if project else cfg.global_path).resolve()
    refs = dst.parent / "references"
    marker = _read_text_or_none(dst.parent / ".mimry_version")
    marker = marker.strip() if marker else ""
    # Older MIMRY installs wrote the constant 0.1.0, or no marker.
    marker_known = marker not in ("", _OLD_MARKER)
    skill_current = _is_current(dst, skill_body(key))
    result = {
        "skill": dst.exists(),
        "references": all(
            _is_current(refs / name, content) for name, content in _REFERENCES.items()
        ),
        "version": skill_current and marker_known,
    }
    always_on_stale = False
    if project and cfg.always_on_file:
        result["always_on"] = _has_always_on(root, cfg)
        always_on_stale = result["always_on"] and not _always_on_current(root, cfg)
    if project and cfg.hook_path:
        result["hooks"] = _has_hook(root, cfg)
    # After `install --no-mcp` a missing registration is the choice, not
    # a fault: the row says so and it does not count against health.
    no_mcp = _read_state(dst).get("no_mcp") is True
    mcp_check = None if _mcp_disabled(False) else mcp_registered(cfg)
    mcp_off = no_mcp and not mcp_check
    # An entry MIMRY cannot write (Zed with comments) is a manual step,
    # not a fault, so it does not count against health.
    mcp_by_hand = (
        not mcp_off
        and mcp_check is False
        and isinstance(cfg.mcp, McpJson)
        and _mcp_by_hand(cfg, _read_json_config(cfg.mcp.path))
    )
    if mcp_check is not None and not mcp_off and not mcp_by_hand:
        result["mcp"] = mcp_check
    # Health is what `mimry install --platform <key>` (plus --project)
    # produces: skill, references, version and MCP registration. Opt-in
    # extras count only when partly installed: for hooks, some MIMRY
    # entries exist but not all three.
    hooks_unreadable = "hooks" in result and result["hooks"] is None
    hooks_partial = "hooks" in result and not result["hooks"] and _has_any_hook(root, cfg) is True
    required_ok = all(v for name, v in result.items() if name not in ("always_on", "hooks"))
    healthy = required_ok and not hooks_partial and not always_on_stale
    code = 0 if healthy else (2 if result["skill"] else 1)
    headline = f"MIMRY skill for {cfg.label} ({_scope(project)})"
    if healthy:
        ui.ok(f"{headline} is installed and up to date")
    elif not result["skill"]:
        ui.warn(f"{headline} is not installed")
    else:
        ui.warn(f"{headline} needs repair")
    if result["version"]:
        version_row = _status_row(True, "Version", marker, "")
    elif not result["skill"]:
        version_row = _status_row(False, "Version", "", "missing")
    else:
        stale_from = f"written by MIMRY {marker}" if marker_known else "written by an older MIMRY"
        version_row = _status_row(False, "Version", "", f"out of date ({stale_from})")
    rows = [
        _status_row(result["skill"], "Skill", _shown(dst, root, project), "missing"),
        _status_row(
            result["references"],
            "References",
            _shown(refs, root, project),
            "missing or out of date",
        ),
        version_row,
    ]
    if "always_on" in result:
        path_text = cfg.always_on_file.as_posix()
        if always_on_stale:
            rows.append(_status_row(False, "Always-on", path_text, "out of date"))
        else:
            rows.append(
                _status_row(
                    True if result["always_on"] else None,
                    "Always-on",
                    path_text,
                    "not added (optional, --always-on)",
                )
            )
    if hooks_unreadable:
        rows.append(
            _status_row(None, "Hook", cfg.hook_path.as_posix(), "unknown, file unreadable")
        )
    elif "hooks" in result:
        hook_state = True if result["hooks"] else (False if hooks_partial else None)
        rows.append(
            _status_row(
                hook_state,
                "Hook",
                cfg.hook_path.as_posix(),
                "incomplete" if hooks_partial else "not added (optional, --hooks)",
            )
        )
        # The opt-in prompt hook shows only once it is added, so an
        # install without it reads as it did before.
        if result["hooks"] and _has_prompt_hook(root, cfg):
            rows.append(_status_row(True, "Prompt hook", cfg.hook_path.as_posix(), ""))
    if "mcp" in result:
        rows.append(_status_row(result["mcp"], "MCP server", "registered", "not registered"))
    elif mcp_off:
        rows.append(_status_row(None, "MCP server", "", "not registered (--no-mcp)"))
    elif mcp_by_hand:
        shown_mcp = ui.display_path(cfg.mcp.path)
        by_hand = f"paste the entry by hand into {shown_mcp}"
        rows.append(_status_row(None, "MCP server", "", by_hand))
    ui.table(rows)
    if not healthy:
        flags = " --project" if project else ""
        flags += " --always-on" if always_on_stale else ""
        flags += _hook_repair_flags(root, cfg) if hooks_partial else ""
        # Keep the install's --no-mcp choice, or repair registers MCP.
        flags += " --no-mcp" if no_mcp else ""
        verb = "install" if not result["skill"] else "repair"
        ui.detail(f"Run `mimry install --platform {key}{flags}` to {verb} it.")
    return result, code


def _write_skill_files(dst: Path, key: str) -> None:
    """The skill, its references and the version marker beside it."""
    _install_references(dst.parent)
    _atomic_write(dst, skill_body(key))
    _atomic_write(dst.parent / ".mimry_version", __version__ + "\n")


# What one install remembers beside its version marker. "no_mcp" is set
# when it was installed with --no-mcp. "created" lists the files and
# folders MIMRY made, as POSIX paths relative to the install's base (see
# _state_base), so uninstall removes only what MIMRY made and the record
# still works after the project folder is moved. It is machine-readable
# and written for every install, so a project's record can be committed.
_STATE_FILE = ".mimry_state.json"


def _state_base(dst: Path, root: Path, project: bool) -> Path:
    """The folder recorded paths are relative to.

    That is the project root, or for an all-projects install the
    platform's config folder.
    """
    return root if project else dst.parents[2]


def _is_absolute_text(text: str) -> bool:
    return (
        PurePosixPath(text).is_absolute()
        or PureWindowsPath(text).is_absolute()
        or bool(PureWindowsPath(text).drive)
    )


def _read_state(dst: Path) -> dict:
    """The install's remembered state; {} when none or unreadable."""
    text = _read_text_or_none(dst.parent / _STATE_FILE)
    try:
        state = json.loads(text) if text else {}
    except ValueError:
        return {}
    return state if isinstance(state, dict) else {}


def _read_created(state: dict, base: Path) -> set[Path]:
    """The recorded created paths, resolved against base.

    An absolute entry, or one that resolves outside base, is ignored.
    The record is not trusted to name anything beyond the install.
    """
    value = state.get("created")
    if not isinstance(value, list):
        return set()
    found: set[Path] = set()
    for text in value:
        if not isinstance(text, str) or _is_absolute_text(text):
            continue
        candidate = (base / text).resolve()
        if candidate.is_relative_to(base):
            found.add(candidate)
    return found


def _missing_paths(targets: list[Path]) -> list[Path]:
    """What writing these files creates.

    That is each target and each folder above it not yet on disk.
    """
    missing: dict[Path, None] = {}
    for target in targets:
        path = target
        while not path.exists() and path.parent != path:
            missing[path] = None
            path = path.parent
    return list(missing)


def _record_install(
    dst: Path,
    *,
    created: list[Path],
    base: Path,
    mcp: bool,
    key: str,
    hooks: bool | None = None,
    prompt_hook: bool = False,
) -> None:
    """Merge what this install created into the record.

    Entries that are absolute or outside base are dropped, not carried
    forward. Also note whether MCP was turned off: a plain install (mcp)
    clears the --no-mcp choice. The platform key joins "platforms", the
    list of platforms installed into this folder. ``hooks`` is the
    choice for the default hooks: false is an opt-out, and a record
    without the field counts as not opted out. ``prompt_hook`` only
    matters with hooks.
    """
    state = _read_state(dst)
    known = _read_created(state, base) | set(created)
    state["created"] = sorted(
        path.relative_to(base).as_posix() for path in known if path.is_relative_to(base)
    )
    if mcp:
        state.pop("no_mcp", None)
    else:
        state["no_mcp"] = True
    if hooks is not None:
        state["hooks"] = hooks
        state["prompt_hook"] = bool(hooks and prompt_hook)
    listed = state.get("platforms")
    state["platforms"] = sorted({*(listed if isinstance(listed, list) else []), key})
    _atomic_write(dst.parent / _STATE_FILE, json.dumps(state, indent=2) + "\n")


def _remove_opted_out_hooks(
    root: Path, cfg: MimryPlatform, dst: Path, *, project: bool, hooks: bool | None
) -> list[Path]:
    """Take MIMRY's hooks out of a scope when the install opted out.

    --no-hooks works as --no-prompt-hook does for the prompt hook. Other
    keys and hooks stay, and a file MIMRY made goes once it is empty.
    """
    if hooks is not False or not _user_level_hooks(cfg.key):
        return []
    scope_root, scope_cfg = _hook_scope(root, cfg, project)
    recorded = frozenset(_read_created(_read_state(dst), _state_base(dst, root, project)))
    return _remove_hooks(scope_root, scope_cfg, recorded)


def _say_removed_hooks(paths: list[Path], root: Path, project: bool) -> None:
    """Name each hooks file an install took MIMRY's hooks out of."""
    for path in paths:
        ui.detail(_settings_line(path, root, project, "hooks"))


def install_skill(
    platform_name: str,
    *,
    project: bool,
    root: Path,
    dry_run: bool = False,
    always_on: bool = False,
    hooks: bool | None = None,
    mcp: bool = True,
    prompt_hook: bool | None = None,
) -> Path:
    key = canonical_platform(platform_name)
    cfg = platforms()[key]
    root = root.resolve()
    # None means the platform's default. Claude Code gets its hooks and
    # the prompt hook by default, in both scopes. Codex's are on at user
    # level only.
    requested_hooks = hooks
    if hooks is None:
        hooks = _default_hooks(key, project)
    if prompt_hook is None:
        prompt_hook = hooks and key == "claude-code"
    # Refuse before writing anything, so a bad flag never leaves a
    # half-done install.
    if always_on and not project:
        raise SystemExit(ui.error_text("--always-on only works with --project"))
    if hooks and not project and not _user_level_hooks(key):
        raise SystemExit(ui.error_text("--hooks only works with --project"))
    if prompt_hook and not hooks:
        raise SystemExit(ui.error_text("--prompt-hook only works with --hooks"))
    if prompt_hook and key != "claude-code":
        raise SystemExit(ui.error_text("--prompt-hook only works with Claude Code"))
    _refuse_throwaway_path_mismatch()
    dst = (root / cfg.project_path if project else cfg.global_path).resolve()
    # The Claude Code plugin ships user-level hooks of its own, so MIMRY
    # adds none beside it. The choice is still recorded as made.
    plugin_hooks = hooks and not project and key == "claude-code" and _plugin_installed()
    add_hooks = hooks and not plugin_hooks
    hook_root, hook_cfg = _hook_scope(root, cfg, project) if hooks else (root, cfg)
    # Codex's user-level hooks already run MIMRY's hooks, so project
    # hooks beside them would run every hook twice.
    if add_hooks and project and key == "codex" and _has_any_hook(*_hook_scope(root, cfg, False)):
        ui.detail("Skipped the project hooks: the Codex user-level hooks already run them")
        add_hooks = False
    # Never merge into a hooks file that cannot be parsed: that would
    # replace everything in it. Skip the hooks, show them, exit 1.
    hooks_problem = _hooks_problem(hook_root, hook_cfg) if add_hooks else None
    if hooks_problem:
        ui.warn(f"Skipped the MIMRY hooks: {hooks_problem}")
        ui.detail('Add them by hand under "hooks" in that file:')
        print(json.dumps({"hooks": _mimry_hook_entries(cfg)}, indent=2))
        add_hooks = False
    extras = []
    if always_on and cfg.always_on_file:
        extras.append(f"always-on instructions in {cfg.always_on_file.as_posix()}")
    hook_target = _install_hooks(hook_root, hook_cfg, dry_run=True) if add_hooks else None
    if hook_target:
        extras.append(f"hooks in {_shown(hook_target, root, project)} that {_hooks_summary()}")
    # --no-prompt-hook drops a prompt hook the install already has
    # (#671).
    dropped_prompt = _dropped_prompt_hook(hook_root, hook_cfg, prompt_hook) if add_hooks else None
    if hook_target and prompt_hook:
        extras.append(
            f"a prompt hook in {_shown(hook_target, root, project)} that names the files to read"
            " first for each task"
        )
    _warn_if_path_differs()
    if dry_run:
        print("Dry run - nothing was written")
        ui.detail(
            f"Would install the MIMRY skill for {cfg.label} ({_scope(project)}) at"
            f" {_shown(dst, root, project)}"
        )
        for extra in extras:
            ui.detail(f"Would add {extra}")
        if plugin_hooks:
            ui.detail(_PLUGIN_HOOKS_NOTE)
        _say_dropped_prompt_hook(dropped_prompt, root, project, dry_run=True)
        if add_hooks and not hook_target:
            ui.detail(f"{cfg.label} has no hook support; the always-on instructions cover it")
        if not _mcp_disabled(not mcp):
            register_mcp(cfg, dry_run=True)
        if hooks_problem:
            raise SystemExit(1)
        return dst
    targets = [dst]
    if always_on and cfg.always_on_file:
        targets.append((root / cfg.always_on_file).resolve())
    if hook_target:
        targets.append(hook_target)
    # Uninstall always removes the skill's own files and folder, so only
    # what is created above or beside them needs recording.
    skill_paths = {dst, dst.parent}
    created = [path for path in _missing_paths(targets) if path not in skill_paths]
    _write_skill_files(dst, key)
    base = _state_base(dst, root, project)
    opted_out = _remove_opted_out_hooks(root, cfg, dst, project=project, hooks=requested_hooks)
    _record_install(
        dst,
        created=created,
        base=base,
        mcp=mcp,
        key=key,
        # A default-off install records no choice.
        hooks=hooks if (requested_hooks is not None or hooks) else None,
        prompt_hook=prompt_hook,
    )
    if always_on:
        _install_always_on(root, cfg, dry_run=False)
    if add_hooks:
        _install_hooks(hook_root, hook_cfg, dry_run=False, prompt=prompt_hook)
    moved_hooks: list[Path] = []
    excluded = False
    if project:
        recorded = frozenset(_read_created(_read_state(dst), base))
        moved_hooks = _move_legacy_hooks(
            root, cfg, recorded, prompt=prompt_hook if add_hooks else None
        )
        excluded = _exclude_hooks_file(root, cfg, recorded)
    ui.ok(f"Installed the MIMRY skill for {cfg.label} ({_scope(project)})")
    ui.detail(_shown(dst, root, project))
    _say_removed_hooks(opted_out, root, project)
    _say_dropped_prompt_hook(dropped_prompt, root, project, dry_run=False)
    for extra in extras:
        ui.detail(f"Added {extra}")
    if plugin_hooks:
        ui.detail(_PLUGIN_HOOKS_NOTE)
    if add_hooks and not hook_target:
        ui.detail(f"{cfg.label} has no hook support; the always-on instructions cover it")
    if hook_target and key == "codex":
        ui.detail("Codex will ask to review the hooks: run /hooks in Codex and trust them")
    if not _mcp_disabled(not mcp):
        register_mcp(cfg, dry_run=False)
    if moved_hooks:
        ui.detail(
            f"Moved MIMRY's hooks from {_LEGACY_HOOK_PATHS[key].as_posix()}"
            f" to {cfg.hook_path.as_posix()}"
        )
    if excluded:
        ui.detail(f"Git ignores {cfg.hook_path.as_posix()} through .git/info/exclude")
    if hooks_problem:
        raise SystemExit(1)
    return dst


_PLUGIN_HOOKS_NOTE = "Skipped the user-level hooks: the MIMRY Claude Code plugin ships its own"


def _dropped_prompt_hook(root: Path, cfg: MimryPlatform, prompt: bool) -> Path | None:
    """The hooks file that a prompt-less install drops the prompt hook
    from, or None when there is none to drop (#671)."""
    if prompt or not _has_prompt_hook(root, cfg):
        return None
    return _install_hooks(root, cfg, dry_run=True)


def _say_dropped_prompt_hook(
    path: Path | None, root: Path, project: bool, *, dry_run: bool
) -> None:
    if path:
        verb = "Would remove" if dry_run else "Removed"
        ui.detail(f"{verb} the prompt hook from {_shown(path, root, project)}")


def _hooks_summary() -> str:
    """What the installed hooks do, for the install message (#673)."""
    return (
        "answer searches for named symbols and broad searches with ranked files,"
        " give each session MIMRY's rules and a repo map, brief subagents,"
        " refresh the index in the background, and close the session's feedback"
        " window when a turn ends"
    )


def _skill_path(cfg: MimryPlatform, root: Path, project: bool) -> Path:
    return (root / cfg.project_path if project else cfg.global_path).resolve()


def _shared_skill_user(key: str, root: Path, project: bool) -> str | None:
    """The label of another platform still installed on this skill file.

    Platforms that resolve to the same SKILL.md share it, and the file
    alone cannot say which of them are installed, so the install record
    lists them. A record from before that list existed names no one,
    so the file goes, as it did then.
    """
    dst = _skill_path(platforms()[key], root, project)
    if not dst.exists():
        return None
    listed = _read_state(dst).get("platforms")
    for other_key, other in platforms().items():
        if other_key == key or _skill_path(other, root, project) != dst:
            continue
        if isinstance(listed, list) and other_key in listed:
            return other.label
    return None


def _forget_platform(dst: Path, key: str) -> None:
    """Drop a platform from the install record of a file that stays."""
    state = _read_state(dst)
    if isinstance(state.get("platforms"), list):
        state["platforms"] = [name for name in state["platforms"] if name != key]
        _atomic_write(dst.parent / _STATE_FILE, json.dumps(state, indent=2) + "\n")


def _remove_skill_files(dst: Path, *, keep_record: bool = False) -> list[Path]:
    """Remove the skill, version marker, state and references.

    The state file stays when keep_record is set, so a later uninstall
    still knows what MIMRY created. Returns what was removed.
    """
    removed: list[Path] = []
    for path in (dst, dst.parent / ".mimry_version"):
        if path.exists():
            path.unlink()
            removed.append(path)
    # Gone before the folders are checked, or the folder is never empty.
    if not keep_record:
        (dst.parent / _STATE_FILE).unlink(missing_ok=True)
    refs = dst.parent / "references"
    if refs.exists():
        _remove_tree(refs)
        removed.append(refs)
    return removed


def _record_still_needed(root: Path, cfg: MimryPlatform, created: frozenset[Path]) -> bool:
    """True while a file MIMRY made still holds its hooks or block.

    The state file then stays, so a later --hooks or --always-on
    uninstall can still delete that file.
    """
    if any(
        path in created and _has_mimry_hooks_at(path) is not False
        for path in _hook_files(root, cfg)
    ):
        return True
    always_file = (root / cfg.always_on_file).resolve() if cfg.always_on_file else None
    return always_file in created and _has_always_on(root, cfg)


def _nothing_to_remove(platform_name: str, *, project: bool) -> str:
    cfg = platforms()[canonical_platform(platform_name)]
    return (
        f"Nothing to remove - the MIMRY skill isn't installed for {cfg.label} ({_scope(project)})."
    )


def _kept_by_uninstall(
    root: Path, cfg: MimryPlatform, *, project: bool, always_on: bool, hooks: bool
) -> list[tuple[str, str]]:
    """What a plain uninstall keeps in the project.

    Each entry pairs what was kept with the flag that removes it.
    """
    kept = []
    if project and not always_on and _has_always_on(root, cfg):
        kept.append(("--always-on", f"the always-on block in {cfg.always_on_file.as_posix()}"))
    if project and not hooks:
        hook_present = _has_any_hook(root, cfg)
        if hook_present is None:
            hooks_file = _shown(root / cfg.hook_path, root, True)
            ui.warn(f"Skipped the hook check: could not read {hooks_file}")
        elif hook_present:
            kept.append(("--hooks", f"the hooks in {cfg.hook_path.as_posix()}"))
    return kept


def _say_kept(kept: list[tuple[str, str]], *, left_over: bool = False) -> None:
    """Name what an uninstall kept, or found left over."""
    if kept:
        flags = " ".join(flag for flag, _ in kept)
        what = " and ".join(what for _, what in kept)
        them = "them" if len(kept) > 1 else "it"
        if left_over:
            ui.detail(f"Still installed: {what}. Add {flags} to remove {them}.")
        else:
            ui.detail(f"Kept {what}. Add {flags} to remove {them} too.")


def uninstall_skill(
    platform_name: str,
    *,
    project: bool,
    root: Path,
    always_on: bool = False,
    hooks: bool = False,
    mcp: bool = True,
    say_nothing: bool = True,
) -> bool:
    key = canonical_platform(platform_name)
    cfg = platforms()[key]
    root = root.resolve()
    dst = _skill_path(cfg, root, project)
    created = frozenset(_read_created(_read_state(dst), _state_base(dst, root, project)))
    # Zed and Agent Skills install the same SKILL.md. While another
    # platform still uses it, the file and its companions stay.
    shared_with = _shared_skill_user(key, root, project)
    # Files go first; the state file records what MIMRY created.
    settings: list[str] = []
    if always_on and project and (path := _remove_always_on(root, cfg, created)):
        settings.append(_settings_line(path, root, project, "always-on block"))
    # Project hooks go with --hooks. Claude Code's user-level hooks are
    # on by default, so they go with the install.
    if (hooks and project) or (not project and _user_level_hooks(key)):
        hook_root, hook_cfg = _hook_scope(root, cfg, project)
        removed_hooks = _remove_hooks(hook_root, hook_cfg, created)
        settings.extend(_settings_line(path, root, project, "hooks") for path in removed_hooks)
        if project:
            _drop_hooks_exclude(hook_root, hook_cfg, removed_hooks)
    keep_record = project and not shared_with and _record_still_needed(root, cfg, created)
    removed: list[Path] = []
    if shared_with:
        _forget_platform(dst, key)
    else:
        removed = _remove_skill_files(dst, keep_record=keep_record)
    mcp_removed = not project and not _mcp_disabled(not mcp) and unregister_mcp(cfg)
    # The skill's own folder is MIMRY's and goes when empty. A folder
    # above it goes only when this install created it, never a user's.
    for index, folder in enumerate((dst.parent, dst.parent.parent, dst.parent.parent.parent)):
        if index and folder not in created:
            break
        try:
            folder.rmdir()
        except OSError:
            break
    if not removed and not settings and not mcp_removed and not shared_with:
        if say_nothing:
            print(_nothing_to_remove(platform_name, project=project))
        return False
    ui.ok(f"Removed MIMRY for {cfg.label} ({_scope(project)})")
    for path in removed:
        ui.detail(ui.faint(_shown(path, root, project)))
    if shared_with:
        ui.detail(f"Kept {_shown(dst, root, project)}: {shared_with} still uses it")
    for line in settings:
        ui.detail(line)
    if mcp_removed:
        ui.detail(f"Removed the MIMRY MCP server from {cfg.label}")
    _say_kept(_kept_by_uninstall(root, cfg, project=project, always_on=always_on, hooks=hooks))
    if project and cfg.mcp is not None and not _mcp_disabled(not mcp):
        ui.detail(
            "Kept the MCP server registration, which every project shares;"
            f" `mimry uninstall --platform {key}` removes it."
        )
    return True


def _plugin_installed() -> bool:
    """True when Claude Code lists the MIMRY plugin as installed.

    Reads Claude Code's installed-plugin list. Any read or parse error
    means the plugin is not installed.
    """
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    base = Path(config_dir) if config_dir else _home() / ".claude"
    try:
        listing = base / "plugins" / "installed_plugins.json"
        data = json.loads(listing.read_text(encoding="utf-8"))
        plugins = data["plugins"]
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return isinstance(plugins, dict) and any(str(key).startswith("mimry@") for key in plugins)


# Git's global excludes file gets these once per machine, so a repo's
# tracked .gitignore needs no MIMRY lines. MIMRY's output lives under
# .mimry/, and each project skill folder is MIMRY's whole folder. Claude
# Code's settings.local.json is per machine and never committed.
# settings.json and hooks.json stay out: a team may commit those.
def _global_ignore_patterns() -> tuple[str, ...]:
    """The lines MIMRY keeps in Git's global ignore file, in a stable
    order. The skill folders come from the platform table."""
    skill_folders = (f"**/{folder}/" for folder in sorted(project_skill_folders()))
    return (".mimry/", *skill_folders, "**/.claude/settings.local.json")


# Installs before #269 also wrote this line in the block.
_LEGACY_BLOCK_PATTERNS = ("mimry-out/",)
_GLOBAL_IGNORE_MARKER = "# MIMRY"


def global_ignore_covers_mimry(lines: list[str]) -> bool:
    return bool({line.strip() for line in lines} & {".mimry/", ".mimry", "/.mimry/", "**/.mimry/"})


def _global_ignore_config(root: Path) -> Path:
    root = root.expanduser().resolve()
    for parent in (root, *root.parents):
        config = parent / ".mimry" / "config.toml"
        if config.is_file():
            return config
    return root / ".mimry" / "config.toml"


def record_global_ignore_opt_out(root: Path) -> None:
    """Record an init choice without replacing other root settings."""
    config = root / ".mimry" / "config.toml"
    existing = config.read_bytes().decode("utf-8") if config.exists() else ""
    try:
        data = tomllib.loads(existing)
    except tomllib.TOMLDecodeError:
        ui.warn("Could not save the global Git ignore choice: .mimry/config.toml is invalid TOML")
        return
    if data.get("no_global_gitignore") is True:
        return
    # Only the top-level key controls this setting.
    parts = re.split(r"(?m)(?=^[ \t]*\[)", existing, maxsplit=1)
    preamble, tables = parts[0], "".join(parts[1:])
    if "no_global_gitignore" in data:
        preamble = re.sub(
            r"(?m)^([ \t]*"
            r"""(?:no_global_gitignore|"no_global_gitignore"|'no_global_gitignore')"""
            r"[ \t]*=[ \t]*)false\b",
            r"\g<1>true",
            preamble,
        )
    else:
        newline = "\r\n" if "\r\n" in existing else "\n"
        preamble = "no_global_gitignore = true" + newline + preamble
    _atomic_write(config, preamble + tables, newline="")


def _global_ignore_path(*, warn: bool = True) -> Path | None:
    """The file Git reads as its global excludes, or None when Git
    cannot say. Asks Git first so a custom core.excludesFile is
    respected, and never writes the user's git config. `warn` is off
    for a read-only check, which reports the miss itself."""
    try:
        res = subprocess.run(
            ["git", "config", "--global", "--get", "core.excludesFile"],
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except FileNotFoundError:
        if warn:
            ui.warn("Git is not on PATH, so the global git ignore file was not updated")
        return None
    # Exit 1 means the key is unset; any other failure is a git error.
    if res.returncode not in (0, 1):
        if warn:
            ui.warn(
                f"git could not read core.excludesFile: {res.stderr.strip() or res.returncode}"
            )
        return None
    configured = res.stdout.strip()
    if res.returncode == 0 and configured:
        return Path(os.path.expanduser(configured))
    xdg = os.environ.get("XDG_CONFIG_HOME")
    return (Path(xdg) if xdg else _home() / ".config") / "git" / "ignore"


def _with_mimry_lines(existing: str, missing: list[str]) -> str:
    """The file text with the missing patterns added.

    They go right after the last line of MIMRY's block, or in a new
    block at the end when there is none. Every other line is kept byte
    for byte.
    """
    newline = "\r\n" if "\r\n" in existing else "\n"
    lines = existing.splitlines(keepends=True)
    known = {*_global_ignore_patterns(), *_LEGACY_BLOCK_PATTERNS}
    start = next(
        (i for i, line in enumerate(lines) if line.strip() == _GLOBAL_IGNORE_MARKER), None
    )
    if start is None:
        lead = "" if not existing or existing.endswith("\n") else newline
        return existing + lead + newline.join([_GLOBAL_IGNORE_MARKER, *missing]) + newline
    end = start + 1
    while end < len(lines) and lines[end].strip() in known:
        end += 1
    if not lines[end - 1].endswith("\n"):
        lines[end - 1] += newline
    lines[end:end] = [pattern + newline for pattern in missing]
    return "".join(lines)


def _add_global_ignore(*, dry_run: bool) -> None:
    """Add the MIMRY patterns that Git's global ignore file lacks. A
    second run finds them all and writes nothing."""
    path = _global_ignore_path()
    if path is None:
        return
    shown = ui.display_path(path)
    try:
        existing = path.read_bytes().decode("utf-8") if path.exists() else ""
    except (OSError, UnicodeDecodeError) as exc:
        ui.warn(f"Could not read {shown}: {exc}")
        return
    lines = existing.splitlines()
    present = {line.strip() for line in lines}
    # An equivalent spelling such as `/.mimry/` already covers .mimry/.
    covered = global_ignore_covers_mimry(lines)
    missing = [
        pattern
        for pattern in _global_ignore_patterns()
        if pattern not in present and not (covered and pattern == ".mimry/")
    ]
    if not missing:
        return
    if dry_run:
        ui.detail(f"Would add MIMRY to the global git ignore: {shown}")
        return
    try:
        _atomic_write(path, _with_mimry_lines(existing, missing), newline="")
    except OSError as exc:
        ui.warn(f"Could not write {shown}: {exc.strerror or exc}")
        ui.detail(f"Add these lines to it by hand: {', '.join(missing)}")
        return
    ui.ok(f"Added MIMRY to the global git ignore: {shown}")


def global_ignore_opted_out(flag: bool = False, *, root: Path | None = None) -> bool:
    """Whether the flag, environment or root setting opts out."""
    if flag or os.environ.get("MIMRY_NO_GLOBAL_GITIGNORE"):
        return True
    if root is None:
        return False
    try:
        data = tomllib.loads(_global_ignore_config(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return data.get("no_global_gitignore") is True


def add_global_ignore(
    *, dry_run: bool = False, opted_out: bool = False, root: Path | None = None
) -> None:
    """Add MIMRY's lines to Git's global ignore file when they are
    missing, unless opted out.

    Install, refresh (and so upgrade) and init all come through here.
    """
    if global_ignore_opted_out(opted_out, root=root):
        return
    _add_global_ignore(dry_run=dry_run)


def _without_mimry_block(lines: list[str]) -> list[str]:
    """The lines with MIMRY's block taken out: its marker line and the
    pattern lines that directly follow it. Everything else is kept."""
    kept: list[str] = []
    in_block = False
    for line in lines:
        text = line.strip()
        if text == _GLOBAL_IGNORE_MARKER:
            in_block = True
            continue
        if in_block and text in (*_global_ignore_patterns(), *_LEGACY_BLOCK_PATTERNS):
            continue
        in_block = False
        kept.append(line)
    return kept


def _uninstall_global_ignore(*, remove: bool) -> bool:
    """Take MIMRY's block out of Git's global ignore file.

    Only when `remove` is set; otherwise say how to, if it is there.
    Returns True when the block was removed.
    """
    path = _global_ignore_path()
    if path is None:
        return False
    shown = ui.display_path(path)
    try:
        raw = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    # Line endings are kept as they are, so only MIMRY's lines change.
    lines = raw.splitlines(keepends=True)
    kept = _without_mimry_block(lines)
    if kept == lines:
        return False
    if not remove:
        ui.detail(
            f"Left MIMRY's lines in the global git ignore ({shown}); add"
            " --git-ignore to remove them"
        )
        return False
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_bytes("".join(kept).encode("utf-8"))
        replace_path(tmp, path)
    except OSError as exc:
        with contextlib.suppress(OSError):
            tmp.unlink()
        ui.warn(f"Could not update {shown}: {exc.strerror or exc}")
        return False
    ui.ok(f"Removed MIMRY from the global git ignore: {shown}")
    return True


def _skill_current(dst: Path, key: str) -> bool:
    """True when the skill, its references and version marker are what
    this MIMRY writes."""
    marker = _read_text_or_none(dst.parent / ".mimry_version")
    return (
        _is_current(dst, skill_body(key))
        and all(
            _is_current(dst.parent / "references" / name, content)
            for name, content in _REFERENCES.items()
        )
        and marker is not None
        and marker.strip() == __version__
    )


def _project_repo_root(start: Path) -> Path | None:
    """The Git repository root that holds start, or None outside one."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=start,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except OSError:
        return None
    top = result.stdout.strip()
    return Path(top) if result.returncode == 0 and top else None


@dataclass(frozen=True)
class InstallRefresh:
    """One MIMRY install that was found, and the paths refresh wrote."""

    name: str
    root: Path
    project: bool
    written: tuple[Path, ...]


def _install_path(cfg: MimryPlatform, root: Path, project: bool) -> Path:
    """Where the skill file of one install lives."""
    return (root / cfg.project_path if project else cfg.global_path).resolve()


def _refresh_hooks(
    key: str, cfg: MimryPlatform, root: Path, project: bool, dst: Path
) -> list[Path]:
    """Rewrite one install's hooks and add the default ones it lacks.

    An install that has hooks keeps and repairs them. Claude Code adds
    its default hooks where there are none, unless the record opted out
    or the plugin ships them. Codex adds its hooks at user level only,
    so a project install gets the repair alone.
    """
    written: list[Path] = []
    if project:
        # Hooks an older install left in the legacy settings file move
        # to the hooks file, as a plain install moves them.
        recorded = frozenset(_read_created(_read_state(dst), _state_base(dst, root, project)))
        moved = _move_legacy_hooks(root, cfg, recorded)
        written.extend(moved)
        if moved:
            return written
    hook_root, hook_cfg = _hook_scope(root, cfg, project)
    present = _has_any_hook(hook_root, hook_cfg)
    if present is None:
        # Same warning as a plain install. Never touch the file (#669).
        for path in _hook_files(hook_root, hook_cfg):
            try:
                _read_hooks_file(path)
            except (OSError, ValueError) as exc:
                ui.warn(
                    f"Skipped the MIMRY hooks: could not read {_shown(path, root, True)}: {exc}"
                )
                break
        return written
    if present:
        # An install that has the prompt hook keeps it.
        prompt = _has_prompt_hook(hook_root, hook_cfg)
    else:
        state = _read_state(dst)
        if not _default_hooks(key, project) or state.get("hooks") is False:
            return written
        if key == "claude-code" and not project and _plugin_installed():
            return written
        prompt = state.get("prompt_hook") is not False
    if not _hooks_current(hook_root, hook_cfg, prompt=prompt):
        written.append(_install_hooks(hook_root, hook_cfg, prompt=prompt))
    return written


def _refresh_one(key: str, cfg: MimryPlatform, root: Path, project: bool) -> InstallRefresh:
    """Rewrite what this one install already has, and nothing else."""
    dst = _install_path(cfg, root, project)
    written: list[Path | None] = []
    if not _skill_current(dst, key):
        _write_skill_files(dst, key)
        written.append(dst)
    if project:
        # Always-on rules and hooks are project-only; they are rewritten
        # only where they were added.
        if cfg.always_on_file and _has_always_on(root, cfg):
            if not _always_on_current(root, cfg):
                written.append(_install_always_on(root, cfg, dry_run=False))
    if cfg.hook_path and (project or _user_level_hooks(key)):
        written.extend(_refresh_hooks(key, cfg, root, project, dst))
    name = f"{cfg.label} (this project)" if project else cfg.label
    return InstallRefresh(name, root, project, tuple(p for p in written if p is not None))


def refresh_installed(start: Path) -> list[InstallRefresh]:
    """Rewrite each MIMRY install that is already there.

    Covers every platform in the user scope and, when start is inside a
    Git repository, that repository's project scope. No skill is added
    and always-on rules stay missing. Claude Code's default hooks are
    added where an install lacks them, unless its record opted out, and
    MCP registration and Git's global ignore are not touched.
    """
    # Refuse like install does: hooks written here would run PATH's
    # older copy.
    _refuse_throwaway_path_mismatch()
    scopes: list[tuple[Path, bool]] = [(start.resolve(), False)]
    repo = _project_repo_root(start)
    if repo is not None:
        scopes.append((repo.resolve(), True))
    found = []
    for key, cfg in platforms().items():
        for root, project in scopes:
            if _install_path(cfg, root, project).exists():
                found.append(_refresh_one(key, cfg, root, project))
    return found


def _join_names(names: list[str]) -> str:
    unique = list(dict.fromkeys(names))
    if len(unique) <= 1:
        return "".join(unique)
    return f"{', '.join(unique[:-1])} and {unique[-1]}"


def _refresh_command(a) -> int:
    """`mimry install --refresh`: the flags it cannot combine with are
    refused before anything is written."""
    clashes = [
        flag
        for flag, given in (
            ("--platform", a.platform),
            ("--project", a.project),
            ("--status", getattr(a, "status", False)),
            ("--dry-run", a.dry_run),
            ("--list-platforms", getattr(a, "list_platforms", False)),
            ("--always-on", a.always_on),
            ("--hooks", a.hooks),
            ("--no-hooks", getattr(a, "no_hooks", False)),
            ("--prompt-hook", getattr(a, "prompt_hook", False)),
            ("--no-prompt-hook", getattr(a, "no_prompt_hook", False)),
        )
        if given
    ]
    if clashes:
        raise SystemExit(
            ui.error_text(
                "--refresh only updates the installs that are already there",
                f"Remove {', '.join(clashes)} to use it.",
            )
        )
    try:
        found = refresh_installed(Path(a.root))
    except OSError as exc:
        ui.fail("Could not refresh the installed MIMRY skills", str(exc))
        return 1
    # Before the early return below: the Claude Code plugin never runs
    # install, so a refresh with no skill installed restores the line.
    add_global_ignore(opted_out=getattr(a, "no_global_gitignore", False), root=Path(a.root))
    if not found:
        ui.ok("No MIMRY skills are installed")
        return 0
    changed = [install for install in found if install.written]
    if changed:
        ui.ok(f"Refreshed the MIMRY skill for {_join_names([i.name for i in changed])}")
    else:
        ui.ok("Installed skills are up to date")
    if getattr(a, "verbose", False):
        for install in changed:
            for path in install.written:
                ui.detail(_shown(path, install.root, install.project))
    return 0


def cmd_install(a) -> int:
    if getattr(a, "refresh", False):
        return _refresh_command(a)
    if getattr(a, "list_platforms", False):
        print(platform_table(verbose=getattr(a, "verbose", False)))
        return 0
    if not a.platform:
        raise SystemExit(
            ui.error_text(
                "Choose a platform with --platform <name>",
                "See them all with `mimry install --list-platforms`.",
            )
        )
    if getattr(a, "status", False):
        return install_status_with_code(a.platform, project=a.project, root=Path(a.root))[1]
    if not a.project and canonical_platform(a.platform) == "claude-code" and _plugin_installed():
        ui.warn("The MIMRY Claude Code plugin is installed")
        ui.detail(
            "It already gives Claude Code the skill, hooks and MCP server. Installing both"
            " runs every hook twice. Uninstall one of them."
        )
        return 1
    no_hooks = getattr(a, "no_hooks", False)
    no_prompt_hook = getattr(a, "no_prompt_hook", False)
    prompt_flag = getattr(a, "prompt_hook", False)
    if a.hooks and no_hooks:
        raise SystemExit(ui.error_text("--hooks and --no-hooks cannot be combined"))
    if prompt_flag and no_prompt_hook:
        raise SystemExit(ui.error_text("--prompt-hook and --no-prompt-hook cannot be combined"))
    # None keeps the platform's default: Claude Code's hooks and prompt
    # hook are on, and Codex's project hooks stay opt-in.
    hooks = False if no_hooks else (True if a.hooks else None)
    prompt_hook = False if no_prompt_hook else (True if prompt_flag else None)
    install_skill(
        a.platform,
        project=a.project,
        root=Path(a.root),
        dry_run=a.dry_run,
        always_on=a.always_on,
        hooks=hooks,
        mcp=not a.no_mcp,
        prompt_hook=prompt_hook,
    )
    # Once per run, after the install itself, so a refused install
    # leaves the machine's git ignore file alone.
    add_global_ignore(
        dry_run=a.dry_run, opted_out=getattr(a, "no_global_gitignore", False), root=Path(a.root)
    )
    return 0


def cmd_uninstall(a) -> int:
    if not a.platform:
        raise SystemExit(ui.error_text("Choose a platform with --platform <name>"))
    removed = uninstall_skill(
        a.platform,
        project=a.project,
        root=Path(a.root),
        always_on=a.always_on,
        hooks=a.hooks,
        mcp=not a.no_mcp,
        say_nothing=False,
    )
    # Git's global ignore is per machine and shared by every install, so
    # it is only touched when asked for. Its "left in place" note only
    # follows an uninstall that removed something.
    remove_ignore = getattr(a, "git_ignore", False)
    ignore_removed = False
    if removed or remove_ignore:
        ignore_removed = _uninstall_global_ignore(remove=remove_ignore)
    # "Nothing to remove" only when nothing at all was removed. Leftover
    # hooks in a project are named here too.
    if not removed and not ignore_removed:
        print(_nothing_to_remove(a.platform, project=a.project))
        root = Path(a.root).resolve()
        cfg = platforms()[canonical_platform(a.platform)]
        kept = _kept_by_uninstall(
            root, cfg, project=a.project, always_on=a.always_on, hooks=a.hooks
        )
        _say_kept(kept, left_over=True)
    return 0
