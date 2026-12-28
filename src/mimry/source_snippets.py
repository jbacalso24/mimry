from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from .freshness import index_freshness
from .intent import query_terms, term_matches_token, text_terms
from .notebooks import notebook_source
from .paths import canonical_cached_rel_path
from .scanner import read_snapshot
from .security import has_sensitive_content, is_sensitive, is_text
from .settings import index_settings

DEFAULT_LINES = 8
DEFAULT_CHARS = 800
DEFAULT_TOTAL_LINES = 40
DEFAULT_TOTAL_CHARS = 4_000


def _positive(name: str, value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _match_line(lines: list[str], query: str) -> int:
    """The first line naming the most query words, matched as ranking
    matches them: whole words and their inflections, without stopwords.
    """
    terms = query_terms(query)
    best, best_hits = 0, 0
    for index, line in enumerate(lines):
        tokens = text_terms(line)
        hits = sum(1 for term in terms if any(term_matches_token(term, t) for t in tokens))
        if hits > best_hits:
            best, best_hits = index, hits
    return best


class LiveSource:
    """Live reads of indexed source, each checked against the index.

    ``check`` and ``read`` are the one safe read that snippets and
    ``mimry symbol --source`` share.
    """

    def __init__(self, root: Path, pointer: dict[str, Any]) -> None:
        self.root = root.resolve()
        # Stat-based freshness is enough: every read's bytes are hashed
        # against the indexed hash, so re-hashing the whole repository
        # on each search would only add cost.
        self.freshness = index_freshness(self.root, pointer)
        self.settings = index_settings(self.root)
        self.changed = set(self.freshness["changed"])
        self.allowed = {record["rel_path"]: record for record in self.freshness["files"]}

    def check(self, rel: str | None) -> str | None:
        """The status that keeps ``rel`` from being read, or None."""
        if rel is None:
            return "unsafe_path"
        if rel in self.changed:
            return "source_changed"
        if rel not in self.allowed:
            return "source_unavailable"
        return None

    def read(self, rel: str) -> tuple[str, str]:
        """(status, text) for a path ``check`` passed: ``ok`` with the
        text, or ``sensitive``, ``source_changed`` or
        ``source_unavailable`` with no text.
        """
        native_paths = self.freshness.get("native_paths", {})
        path = Path(native_paths.get(rel, self.root / Path(rel)))
        try:
            if is_sensitive(path):
                return "sensitive", ""
            if not is_text(path):
                raise ValueError("not text")
            data, _ = read_snapshot(path, root=self.root, settings=self.settings)
            digest = hashlib.sha256(data).hexdigest()
            if path.suffix.lower() == ".ipynb":
                # The Python text the index holds, never the JSON.
                data = notebook_source(data)
                if data is None:
                    return "source_unavailable", ""
            if has_sensitive_content(path, data=data):
                return "sensitive", ""
            expected = self.freshness["verified_hashes"].get(rel) or self.allowed[rel].get("hash")
            if not expected or digest != expected:
                return "source_changed", ""
            return "ok", data.decode("utf-8")
        except (OSError, UnicodeError, ValueError):
            return "source_unavailable", ""


def with_source_snippets(
    rows: list[dict[str, Any]],
    *,
    root: Path,
    pointer: dict[str, Any],
    query: str,
    lines_per_result: int = DEFAULT_LINES,
    chars_per_result: int = DEFAULT_CHARS,
    total_lines: int = DEFAULT_TOTAL_LINES,
    total_chars: int = DEFAULT_TOTAL_CHARS,
) -> list[dict[str, Any]]:
    """Attach bounded, live-source snippets to ranked rows.

    Cached paths are untrusted. Only current indexed regular files are
    read through the scanner's safe snapshot primitive.
    """
    lines_per_result = _positive("snippet_lines", lines_per_result)
    chars_per_result = _positive("snippet_chars", chars_per_result)
    remaining_lines = _positive("snippet_total_lines", total_lines)
    remaining_chars = _positive("snippet_total_chars", total_chars)
    live = LiveSource(root, pointer)
    output: list[dict[str, Any]] = []

    for original in rows:
        row = dict(original)
        rel = canonical_cached_rel_path(row.get("path"))
        status = live.check(rel)
        if status is None and (remaining_lines <= 0 or remaining_chars <= 0):
            status = "global_limit"
        if status is None:
            status, text = live.read(rel)
            if status == "sensitive":
                status = "source_unavailable"
        if status == "ok":
            source_lines = text.splitlines()
            if source_lines:
                start_index = _match_line(source_lines, query)
                take = min(lines_per_result, remaining_lines, len(source_lines) - start_index)
                selected = source_lines[start_index : start_index + take]
                rendered = "\n".join(selected)
                char_cap = min(chars_per_result, remaining_chars)
                clipped = rendered[:char_cap].rstrip("\r\n")
                # A selected blank first line is still one source line,
                # even when clipping/rstrip leaves an empty string.
                used_lines = 1 + clipped.count("\n")
                end_line = start_index + used_lines
                truncated = clipped != rendered or start_index + take < len(source_lines)
                row["snippet"] = {
                    "start_line": start_index + 1,
                    "end_line": end_line,
                    "text": clipped,
                    "truncated": truncated,
                }
                remaining_lines -= used_lines
                remaining_chars -= len(clipped)
            else:
                status = "source_unavailable"
        if status != "ok":
            row["snippet"] = {"status": status, "truncated": status == "global_limit"}
        output.append(row)
    return output
