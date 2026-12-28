from __future__ import annotations

import json
import os
import sqlite3
import sys
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any

from . import ui
from .cache_safety import UnsafeCachePathError, validated_current_root_cache_path
from .paths import idx_path, mdir, pointer_file, roots_file
from .state import (
    StateCorruptionError,
    atomic_write_json,
    atomic_write_text,
    exclusive_file_lock,
    load_json_state,
    path_is_dir,
    read_scope,
    shared_file_lock,
    validate_generation,
)

COPIED_FOLDER_HEADLINE = "This .mimry folder was copied from another location"


def copied_folder_lines(recorded_root: Path, current_root: Path) -> tuple[str, ...]:
    """Headline and detail lines for a copied folder."""
    return (
        COPIED_FOLDER_HEADLINE,
        f"It belongs to:  {recorded_root}",
        f"This folder:    {current_root}",
        "Delete the .mimry folder here, then run `mimry init` again.",
    )


def copied_folder_sentence(recorded_root: Path, current_root: Path) -> str:
    """Sentence form of copied_folder_lines, for MCP and stderr."""
    return (
        f"{COPIED_FOLDER_HEADLINE}. It belongs to {recorded_root}. This folder is {current_root}."
    )


class RootIdentityError(RuntimeError):
    """A root-local pointer opened from a different filesystem root."""

    def __init__(self, recorded_root: Path, current_root: Path):
        self.recorded_root = recorded_root
        self.current_root = current_root
        super().__init__(copied_folder_sentence(recorded_root, current_root))


def _recovery_notice(path: Path) -> None:
    print(
        ui.error_text(
            f"Repaired damaged MIMRY data in {path.name}",
            f"It could not be read, so MIMRY restored the last good copy from {path.name}.bak.",
            f"File: {path}",
            kind="warn",
        ),
        file=sys.stderr,
    )


def _pointer_lock(root: Path) -> Path:
    p = pointer_file(root)
    return p.with_name(f"{p.name}.lock")


def _load_pointer_unlocked(
    root,
    *,
    validate_active_generation: bool = True,
    validate_root_identity: bool = True,
):
    p = pointer_file(root)
    payload, recovered = load_json_state(
        p,
        default=None,
        recover_backup=True,
        validator=lambda value: (
            isinstance(value, dict)
            and all(
                isinstance(value.get(key), str) and value[key]
                for key in ("rootId", "rootPath", "indexPath")
            )
        ),
        expected="a pointer object with non-empty rootId, rootPath, and indexPath strings",
    )
    if recovered:
        _recovery_notice(p)
    if payload and validate_root_identity:
        current_root = Path(root).expanduser().resolve(strict=False)
        recorded_root = Path(payload["rootPath"]).expanduser().resolve(strict=False)
        if recorded_root != current_root:
            raise RootIdentityError(recorded_root, current_root)
    if payload and validate_active_generation:
        validate_generation(payload)
    return payload


def load_pointer(
    root,
    *,
    validate_active_generation: bool = True,
    validate_root_identity: bool = True,
):
    # A folder never set up has no .mimry/ to lock in. Creating one to
    # answer "not set up" would leave a stray lock file behind.
    if not path_is_dir(mdir(Path(root))):
        return None
    with exclusive_file_lock(_pointer_lock(Path(root))):
        return _load_pointer_unlocked(
            root,
            validate_active_generation=validate_active_generation,
            validate_root_identity=validate_root_identity,
        )


def save_pointer(root, ptr):
    p = pointer_file(root)
    with exclusive_file_lock(_pointer_lock(Path(root))):
        atomic_write_json(p, ptr, keep_backup=True)


@contextmanager
def active_index_pointer(
    root: Path,
    *,
    exclusive: bool = False,
    validate: bool = True,
    normalize_stale_index_path: bool = False,
    lock_timeout: float | None = None,
):
    """Resolve and retain the active generation for one complete
    operation. ``lock_timeout`` bounds the wait for the operation lock;
    None uses the MIMRY default.

    The pointer is sampled once to locate the stable per-root lock, then
    loaded again under that lock. Publications, GC, feedback writes, and
    current-cache wipes take the exclusive side; readers retain the
    shared side until every generation artifact they use has been
    consumed.
    """
    if normalize_stale_index_path and not exclusive:
        raise ValueError(
            "stale index paths may only be normalized under an exclusive operation lock"
        )

    root = Path(root).resolve()
    initial = load_pointer(root, validate_active_generation=False)
    if not initial:
        yield None
        return
    if normalize_stale_index_path:
        # Index/rebuild is the migration boundary for pointers copied
        # from an old profile/cache home. Lock only the root's cache in
        # the *current* MIMRY_CACHE_HOME; never lock, read, or delete
        # through the stale path.
        base = validated_current_root_cache_path(
            idx_path(initial["rootId"]), initial["rootId"], None, root
        )
    else:
        base = validated_current_root_cache_path(
            Path(initial["indexPath"]), initial["rootId"], initial.get("generationId"), root
        )
    lock = exclusive_file_lock if exclusive else shared_file_lock
    # Readers memoize generation validation and freshness from the
    # moment the shared lock is held; writers change the generation and
    # never memoize.
    with (
        lock(base / "operation.lock", timeout=lock_timeout),
        nullcontext() if exclusive else read_scope(),
    ):
        current = load_pointer(root, validate_active_generation=validate)
        if not current:
            raise UnsafeCachePathError(
                "MIMRY root pointer disappeared while waiting for the operation lock"
            )
        if current.get("rootId") != initial.get("rootId"):
            raise UnsafeCachePathError(
                "MIMRY root index scope changed while waiting for the operation lock; retry"
            )
        if normalize_stale_index_path:
            try:
                current_base = validated_current_root_cache_path(
                    Path(current["indexPath"]),
                    current["rootId"],
                    current.get("generationId"),
                    root,
                )
            except UnsafeCachePathError:
                current = {**current, "indexPath": str(base), "lastIndexedAt": None}
                current.pop("generationId", None)
                current_base = base
        else:
            current_base = validated_current_root_cache_path(
                Path(current["indexPath"]), current["rootId"], current.get("generationId"), root
            )
        if current_base != base:
            raise UnsafeCachePathError(
                "MIMRY root index scope changed while waiting for the operation lock; retry"
            )
        yield current


def _canonical_root_path(value: Any) -> str:
    path = Path(str(value)).expanduser().resolve(strict=False)
    return os.path.normcase(str(path))


def _entry_recency(entry: dict[str, Any]) -> tuple[str, str, str]:
    return (
        str(entry.get("lastIndexedAt") or ""),
        str(entry.get("createdAt") or ""),
        str(entry.get("rootId") or ""),
    )


def _dedupe_roots(roots: Any, *, preferred: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    by_path: dict[str, dict[str, Any]] = {}
    preferred_key = _canonical_root_path(preferred["rootPath"]) if preferred else ""
    preferred_id = str(preferred["rootId"]) if preferred else ""
    for raw in roots if isinstance(roots, list) else []:
        if not isinstance(raw, dict) or not raw.get("rootPath") or not raw.get("rootId"):
            continue
        entry = dict(raw)
        key = _canonical_root_path(entry["rootPath"])
        if preferred is not None and (
            key == preferred_key or str(entry["rootId"]) == preferred_id
        ):
            # The root-local pointer is authoritative when a root is
            # registered. Remove both stale path aliases and stale
            # locations for its root ID before inserting the preferred
            # record below.
            continue
        entry["rootPath"] = str(Path(entry["rootPath"]).expanduser().resolve(strict=False))
        current = by_path.get(key)
        if current is None or _entry_recency(entry) > _entry_recency(current):
            by_path[key] = entry
    if preferred is not None:
        entry = dict(preferred)
        entry["rootPath"] = str(Path(entry["rootPath"]).expanduser().resolve(strict=False))
        by_path[preferred_key] = entry
    return sorted(by_path.values(), key=lambda entry: os.path.normcase(entry["rootPath"]))


def _load_root_registry_unlocked() -> tuple[dict[str, Any], bool]:
    p = roots_file()
    payload, recovered = load_json_state(
        p,
        default={"roots": []},
        recover_backup=True,
        validator=lambda value: (
            isinstance(value, dict) and isinstance(value.get("roots", []), list)
        ),
        expected="an object containing a roots array",
    )
    if recovered:
        _recovery_notice(p)

    deduped = _dedupe_roots(payload.get("roots", []))
    repaired = deduped != payload.get("roots", [])
    return {**payload, "roots": deduped}, repaired


def load_root_registry(*, repair: bool = True) -> dict[str, Any]:
    p = roots_file()
    with exclusive_file_lock(p.with_name(f"{p.name}.lock")):
        registry, needs_repair = _load_root_registry_unlocked()
        if repair and needs_repair:
            atomic_write_json(p, registry, keep_backup=True)
        return registry


def register_root(ptr):
    p = roots_file()
    with exclusive_file_lock(p.with_name(f"{p.name}.lock")):
        registry, _ = _load_root_registry_unlocked()
        registry["roots"] = _dedupe_roots(registry.get("roots", []), preferred=ptr)
        atomic_write_json(p, registry, keep_backup=True)


def prune_root_registry() -> list[dict[str, Any]]:
    """Forget registered roots whose folder is gone; return them."""
    p = roots_file()
    with exclusive_file_lock(p.with_name(f"{p.name}.lock")):
        registry, _ = _load_root_registry_unlocked()
        roots = registry.get("roots", [])
        removed = [entry for entry in roots if not Path(entry["rootPath"]).expanduser().exists()]
        if removed:
            registry["roots"] = [entry for entry in roots if entry not in removed]
            atomic_write_json(p, registry, keep_backup=True)
        return removed


FILES_FTS_CREATE = (
    "create virtual table if not exists files_fts using fts5(file_id unindexed, "
    "rel_path, filename, extension, content_hint, metadata_text, body)"
)


def connect(idx):
    idx.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(idx / "mimry.sqlite")
    con.executescript(
        """create table if not exists files(file_id text primary key, rel_path text, filename """
        """text, extension text, adapter text, parse_status text, content_hint text, """
        """metadata_text text); """
        """create table if not exists symbols(symbol_id text primary key, file_id text, name """
        """text, kind text, language text, line_start integer); """
        f"{FILES_FTS_CREATE}; "
        """create table if not exists index_generation(generation_id text primary key, """
        """created_at text not null, semantic_checksum text);"""
    )
    generation_columns = {row[1] for row in con.execute("pragma table_info(index_generation)")}
    if "semantic_checksum" not in generation_columns:
        con.execute("alter table index_generation add column semantic_checksum text")
    # Imported here: the feedback, history and semantic modules pull in
    # the whole intent stack, which a flush that only takes the lock
    # never needs.
    from .feedback import ensure_feedback_schema
    from .history import ensure_history_schema
    from .semantic import ensure_semantic_schema

    ensure_feedback_schema(con)
    ensure_history_schema(con)
    ensure_semantic_schema(con)
    return con


def connect_read_only(idx: Path) -> sqlite3.Connection:
    """Open an existing index read-only, for a refusing cache.

    Unlike connect(), it creates nothing and changes no schema.
    """
    return sqlite3.connect((idx / "mimry.sqlite").as_uri() + "?mode=ro", uri=True)


def write_jsonl(path, rows):
    from .security import sanitize_data

    redacted: dict[str, str] = {}
    atomic_write_text(
        path,
        "".join(json.dumps(sanitize_data(row, redacted), sort_keys=True) + "\n" for row in rows),
    )


def load_jsonl(path):
    path = Path(path)
    if not path.exists():
        return []
    try:
        lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        try:
            # One parse of the whole file is several times faster.
            rows = json.loads(f"[{','.join(lines)}]")
            if len(rows) == len(lines):
                return rows
        except json.JSONDecodeError:
            pass  # Line by line, so the error names its place.
        return [json.loads(line) for line in lines]
    except json.JSONDecodeError as exc:
        raise StateCorruptionError(
            path, f"invalid JSONL at line {exc.lineno}, column {exc.colno}"
        ) from exc
    except UnicodeError as exc:
        raise StateCorruptionError(path, "file is not valid UTF-8") from exc
