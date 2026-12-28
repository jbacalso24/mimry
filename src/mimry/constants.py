from __future__ import annotations

import re

SCHEMA_VERSION = "0.2.0"
# Index settings committed at the root of the indexed folder.
SETTINGS_FILE = "mimry.toml"
# A compiler's index of definitions and references, read when present.
SCIP_FILE = "index.scip"
HEAVY_IGNORES = {
    # Tester-owned acceptance suites are intentionally outside ordinary
    # agent indexing. This is cooperative workflow isolation, not a
    # secrecy boundary: a user with repository access can still open the
    # source directly.
    "acceptance_tests",
    "node_modules",
    "dist",
    "build",
    ".next",
    ".nuxt",
    "coverage",
    ".git",
    ".mimry",
    # Output from before it moved under .mimry/. A stray root copy
    # must not be indexed as source, so keep it.
    "mimry-out",
    ".cache",
    ".expo",
    ".vs",
    "target",
    "bin",
    "obj",
    "vendor",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".venv",
    "venv",
}
# Symbols that are not code: Markdown headings, SQL schema objects and
# the keys of data files. The impact command and the PreToolUse hook
# both skip them. A Terraform resource is code, and so is a SQL function
# or trigger, so they stay.
NON_CODE_KINDS = frozenset({"heading", "sql_table", "key", "table", "view", "index", "sequence"})
SENSITIVE_PATTERNS = [
    ".env",
    "*.env",
    ".env.*",
    ".npmrc",
    ".yarnrc",
    ".pypirc",
    ".netrc",
    "npmrc",
    "yarnrc",
    "pypirc",
    "netrc",
    "GoogleService-Info.plist",
    "google-services.json",
    "service-account*.json",
    "*service_account*.json",
    "*service-account*.json",
    "*firebase-adminsdk*.json",
    "kubeconfig",
    "*.pem",
    "*.key",
    "id_rsa",
    "id_ed25519",
    "secrets.*",
    "credentials.*",
    "credential.*",
    "*private-key*.json",
    "*private_key*.json",
    "*private-key*.yaml",
    "*private_key*.yaml",
    "*private-key*.yml",
    "*private_key*.yml",
    "*private-key*.toml",
    "*private_key*.toml",
    "*.p12",
    "*.pfx",
]
TEXT_EXTS = {
    ".py",
    ".ipynb",
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".ts",
    ".tsx",
    ".mts",
    ".cts",
    # Keep in step with core.languages.EXTENSION_LANGUAGE. A parsed
    # language missing here is scanned for symbols but never for secrets
    # (has_sensitive_content returns False outside this set) and yields
    # no content hint, so it silently gets weaker search and no secret
    # protection.
    ".cs",
    ".vb",
    ".go",
    ".rs",
    ".java",
    ".php",
    ".c",
    ".h",
    ".cc",
    ".cpp",
    ".cxx",
    ".hh",
    ".hpp",
    ".hxx",
    ".rb",
    ".kt",
    ".kts",
    ".scala",
    ".sc",
    ".groovy",
    ".gradle",
    ".gvy",
    ".swift",
    ".bash",
    ".ps1",
    ".psm1",
    ".lua",
    ".pl",
    ".pm",
    ".dart",
    ".m",
    ".zig",
    ".ex",
    ".exs",
    ".hs",
    ".ml",
    ".mli",
    ".r",
    ".jl",
    ".sol",
    ".f90",
    ".f95",
    ".f03",
    ".f08",
    ".pas",
    ".pp",
    ".dpr",
    ".lpr",
    ".md",
    ".txt",
    ".json",
    ".yaml",
    ".yml",
    ".toml",
    ".ini",
    ".cfg",
    ".css",
    ".scss",
    ".html",
    ".htm",
    ".vue",
    ".svelte",
    ".xml",
    ".xsd",
    ".csproj",
    ".fsproj",
    ".vbproj",
    ".props",
    ".targets",
    ".xaml",
    ".resx",
    ".nuspec",
    ".tf",
    ".tfvars",
    ".hcl",
    ".proto",
    ".graphql",
    ".gql",
    ".jsonc",
    ".sql",
    ".sh",
    ".pbxproj",
    ".entitlements",
    ".plist",
}
IMPORT_RE = re.compile(r"(?:from|import)\s+['\"]([^'\"]+)['\"]|import\s+([\w./@-]+)")
# CommonJS: const x = require("./mod"). Without this a require-based
# file has no import edges, so its cross-file calls can never resolve.
REQUIRE_RE = re.compile(r"require\(\s*['\"]([^'\"]+)['\"]\s*\)")
EXPORT_RE = re.compile(
    r"export\s+(?:default\s+)?(?:function|class|const|let|var)?\s*([A-Za-z_$][\w$]*)?"
)
# The MIMRY MCP tools whose `query` argument is free text. Claude Code
# names an MCP tool mcp__<server>__<tool>, and a plugin's server
# mcp__plugin_<plugin>_<server>__<tool>; the plugin and the user install
# both name the server mimry.
MCP_QUERY_TOOLS = (
    "brief",
    "context",
    "explain",
    "find",
    "history",
    "preflight",
    "related",
    "route",
    "semantic",
    "why",
)
MCP_QUERY_NAME = r"mcp__(?:plugin_mimry_)?mimry__mimry_(?:" + "|".join(MCP_QUERY_TOOLS) + r")"
