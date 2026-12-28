"""Path and identity utilities for MIMRY.

CRITICAL: NFC normalization is the single canonical form for all paths
and filenames used in identity-bearing metadata (file_id, rel_path,
filename, extension, metadata_text, semantic chunks, and canonical
digest).

This ensures that checkouts where the filesystem stores filenames in NFC
vs NFD (a precomposed accented character vs the same letter followed by
a combining accent) produce identical records, hashes, and search
indices. The raw native path is preserved only in the "path" field.

All identity-bearing path fields MUST derive from canonical_rel_path()
or Path(canonical_rel_path()).name / .suffix.
"""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import unicodedata
from datetime import UTC, datetime
from pathlib import Path


def now():
    return datetime.now(UTC).isoformat()


def cache_home():
    # Resolve the override first. Passing Path.home() as a get() default
    # evaluates it eagerly, so an explicit MIMRY_CACHE_HOME still
    # crashed in environments without a resolvable home directory
    # (Windows sandboxes with no USERPROFILE).
    configured = os.environ.get("MIMRY_CACHE_HOME")
    if configured:
        return Path(configured).expanduser()
    return Path.home() / ".cache" / "mimry"


def roots_file():
    return cache_home() / "roots.json"


def idx_path(root_id):
    return cache_home() / "indexes" / root_id


def mdir(root):
    return root / ".mimry"


def pointer_file(root):
    return mdir(root) / "pointer.json"


def output_dir(root):
    return mdir(root) / "mimry-out"


def context_file(root):
    return output_dir(root) / "context" / "latest.md"


TASK_PACK_PATTERN = re.compile(r"^[a-z0-9-]+-[0-9a-f]{8}\.md$")
_TASK_SLUG_LIMIT = 48


def task_context_file(root, query: str) -> Path:
    """The context pack file for one task, named from its query.

    The same query always maps to the same file, so re-running a task
    updates its own pack. Different queries map to different files.
    """
    digest = hashlib.sha256(query.encode("utf-8")).hexdigest()[:8]
    return output_dir(root) / "context" / f"{_task_slug(query)}-{digest}.md"


def _task_slug(query: str) -> str:
    words = re.findall(r"[a-z0-9]+", query.lower())
    slug = ""
    for word in words:
        candidate = f"{slug}-{word}" if slug else word
        if len(candidate) > _TASK_SLUG_LIMIT:
            break
        slug = candidate
    if not slug and words:
        # One word longer than the limit has no boundary to cut at.
        slug = words[0][:_TASK_SLUG_LIMIT]
    return slug or "task"


def graph_output_dir(root):
    return output_dir(root) / "graph"


def stable_id(*parts):
    return hashlib.sha256("::".join(map(str, parts)).encode()).hexdigest()[:24]


def canonical_rel_path(path, root) -> str:
    """The canonical repository-relative identity of a file.

    POSIX separators, NFC-normalized Unicode, case preserved. This is
    the single normalization rule for sorting and identity on Linux,
    macOS, and Windows. Sorting on the resulting str uses codepoint
    order, which is locale-independent.
    """
    rel = Path(path).relative_to(root).as_posix()
    return unicodedata.normalize("NFC", rel)


def normalize_file_filter(file: str, root) -> str:
    """A user's ``--file`` value as a repo-relative POSIX path.

    Backslashes, ``./`` and ``..`` segments are normalised, and an
    absolute path inside ``root`` becomes root-relative. A path outside
    ``root`` comes back unchanged, so it matches no file.
    """
    text = file.strip().replace("\\", "/")
    if Path(text).is_absolute():
        try:
            text = Path(text).resolve().relative_to(Path(root).resolve()).as_posix()
        except (OSError, ValueError):
            return text
    return posixpath.normpath(text)


def indexed_file_filter(file: str, root, indexed) -> str:
    """The indexed path a user's ``--file`` value names.

    An exact match, or a path ending in the value, wins as the graph
    filter reads it. Otherwise the one indexed path that matches
    ignoring case. Two or none keep the normalized value, which then
    matches nothing.
    """
    wanted = normalize_file_filter(file, root)
    if any(p == wanted or p.endswith("/" + wanted) for p in indexed):
        return wanted
    folded = wanted.casefold()
    found = [p for p in indexed if p.casefold() == folded or p.casefold().endswith("/" + folded)]
    return found[0] if len(found) == 1 else wanted


def canonical_cached_rel_path(value: object) -> str | None:
    """Canonicalize an untrusted cached repository path, or reject it.

    Cached/legacy graph and retrieval artifacts may carry native
    separators or redundant ``.`` components. They must compare in the
    same NFC/POSIX identity domain as indexed paths. Absolute and
    traversal-bearing values are rejected rather than resolved because
    they are unsafe at a repository deny boundary.
    """
    if not isinstance(value, str) or not value or "\x00" in value:
        return None
    portable = value.replace("\\", "/")
    # Any leading Windows drive designator is outside the
    # repository-relative identity domain. This includes drive-relative
    # and malformed forms such as ``C:app/x``, ``C:.\\app\\x``, and
    # ``C::app/x`` as well as ``C:/app/x``.
    if portable.startswith("/") or re.match(r"^[A-Za-z]:", portable):
        return None
    parts: list[str] = []
    for part in portable.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            return None
        parts.append(part)
    if not parts:
        return None
    return unicodedata.normalize("NFC", "/".join(parts))


def repo_root():
    return Path(__file__).resolve().parents[2]


def _root_id_from_pointer(root: Path) -> str | None:
    try:
        payload = json.loads(pointer_file(root).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    root_id = payload.get("rootId")
    return root_id if isinstance(root_id, str) and root_id else None
