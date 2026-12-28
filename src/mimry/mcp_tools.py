"""MIMRY tool functions, served by mimry.mcp_server."""

from __future__ import annotations

import contextlib
import contextvars
import io
import sys
from functools import wraps
from inspect import signature
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

from mimry import __version__
from mimry.adapters import list_adapters
from mimry.cache_safety import (
    CACHE_NOT_WRITABLE_HINT,
    READ_ONLY_CACHE_STALE_WARNING,
    IndexOutsideCacheError,
    UnsafeCachePathError,
    cache_writable,
    cache_write_denied,
)
from mimry.core.artifacts import CALL_DIRECTIONS, graph_health
from mimry.core.languages import language_counts
from mimry.digest import canonical_digest
from mimry.feedback import feedback_payload_from_args, record_feedback
from mimry.freshness import index_freshness
from mimry.history import history_payload
from mimry.indexer import write_index
from mimry.lifecycle import (
    INDEX_REBUILT_NOTE,
    answers_from_read_only_cache,
    build_graph_first,
    change_summary,
    rebuild_outdated_index,
    refresh_if_stale,
    require,
    run_init,
    run_refresh,
)
from mimry.mcp_protocol import exit_message, exit_status, tool
from mimry.paths import context_file, task_context_file
from mimry.plan import (
    InvalidPlanError,
    PlanError,
    PlanStore,
    canonical_plan,
    plan_digest,
    render_markdown,
    render_terminal,
)
from mimry.queries import (
    IMPACT_MAX_DEPTH,
    calls_payload,
    explain_payload,
    impact_payload,
    outline_payload,
    oversized_message,
    path_payload,
    run_path,
    run_preflight,
    symbol_matches,
    symbol_source,
    why_payload,
    write_context_pack,
)
from mimry.routing import route_payload, write_brief
from mimry.search import find_rows
from mimry.security import (
    redact_sensitive_text,
    safe_root,
    sanitize_data,
    sanitize_query,
)
from mimry.semantic import semantic_health, semantic_rows
from mimry.session import flush_session_feedback, record_query
from mimry.source_snippets import with_source_snippets
from mimry.state import (
    GENERATION_SCHEMA_VERSION,
    IndexSchemaMigrationError,
    StateCorruptionError,
    StateLockTimeoutError,
    UnsupportedIndexSchemaError,
)
from mimry.storage import (
    RootIdentityError,
    active_index_pointer,
    connect,
    connect_read_only,
    load_pointer,
)


def _schema_upgrade_error_payload(
    exc: IndexSchemaMigrationError, *, root: Path | None = None
) -> dict[str, Any]:
    """Handle IndexSchemaMigrationError: an upgrade, not corruption."""
    message = str(exc)
    return {
        "returncode": 2,
        "initialized": True,
        **({"root": str(root)} if root is not None else {}),
        "state_error": message,
        "error": {
            "code": "index_schema_outdated",
            "message": message,
            "path": str(exc.path),
            "detail": exc.detail,
            "generation_id": exc.generation_id,
            "schema_version": exc.schema_version,
        },
        "recommended": "Run `mimry index` to rebuild the index. Source files are unaffected.",
    }


def _unsupported_schema_error_payload(
    exc: UnsupportedIndexSchemaError, *, root: Path | None = None
) -> dict[str, Any]:
    message = str(exc)
    return {
        "returncode": 2,
        "initialized": True,
        **({"root": str(root)} if root is not None else {}),
        "state_error": message,
        "error": {
            "code": "index_schema_unsupported",
            "message": message,
            "path": str(exc.path),
            "detail": exc.detail,
            "generation_id": exc.generation_id,
            "schema_version": exc.schema_version,
        },
        "recommended": "Upgrade to a newer MIMRY client before reading or rebuilding this index.",
    }


def _state_error_payload(exc: StateCorruptionError, *, root: Path | None = None) -> dict[str, Any]:
    message = str(exc)
    return {
        "returncode": 2,
        "initialized": False,
        **({"root": str(root)} if root is not None else {}),
        "state_error": message,
        "error": {
            "code": "state_corruption",
            "message": message,
            "path": str(exc.path),
            "backup": str(exc.backup) if exc.backup else None,
            "detail": exc.detail,
        },
        "recommended": (
            "Preserve the corrupt state file and follow the recovery action in state_error."
        ),
    }


def _root_identity_recommended(exc: RootIdentityError) -> str:
    return (
        f"Delete the .mimry folder in {exc.current_root}, then run `mimry init`"
        " (or mimry_preflight) there."
    )


def _flush_session(func, args, kwargs) -> None:
    """Turn the session windows a query just closed into feedback.

    The tool has released its index lock by now. Never raises.
    """
    try:
        root = signature(func).bind_partial(*args, **kwargs).arguments.get("root")
        flush_session_feedback(_root(root if isinstance(root, str) else None))
    except Exception:
        pass


def _state_guard(func):
    """One structured corruption envelope for direct/protocol calls."""

    def run(args, kwargs, rebuild):
        try:
            if rebuild:
                root = signature(func).bind_partial(*args, **kwargs).arguments.get("root")
                rebuild_outdated_index(_root(root if isinstance(root, str) else None))
            result = func(*args, **kwargs)
            _flush_session(func, args, kwargs)
            if rebuild and isinstance(result, dict):
                result["index_rebuilt"] = INDEX_REBUILT_NOTE
            return sanitize_data(result)
        except UnsupportedIndexSchemaError as exc:
            root = signature(func).bind_partial(*args, **kwargs).arguments.get("root")
            return sanitize_data(
                _unsupported_schema_error_payload(
                    exc, root=_root(root) if isinstance(root, str) else None
                )
            )
        except IndexSchemaMigrationError as exc:
            # Must catch before StateCorruptionError since it's a
            # subclass
            if not rebuild:
                # Rebuild once, then retry through this envelope.
                return run(args, kwargs, rebuild=True)
            root = signature(func).bind_partial(*args, **kwargs).arguments.get("root")
            return sanitize_data(
                _schema_upgrade_error_payload(
                    exc, root=_root(root) if isinstance(root, str) else None
                )
            )
        except StateCorruptionError as exc:
            root = signature(func).bind_partial(*args, **kwargs).arguments.get("root")
            return sanitize_data(
                _state_error_payload(exc, root=_root(root) if isinstance(root, str) else None)
            )
        except PermissionError as exc:
            if not cache_write_denied(exc):
                raise
            return {
                "returncode": 2,
                "error": {
                    "code": "cache_read_only",
                    "message": "MIMRY cannot write its read-only cache.",
                },
                "recommended": CACHE_NOT_WRITABLE_HINT,
            }
        except StateLockTimeoutError as exc:
            return sanitize_data(
                {
                    "returncode": 2,
                    "error": {
                        "code": "lock_timeout",
                        "message": str(exc),
                        "path": str(exc.path),
                        "timeout": exc.timeout,
                        "holder": exc.holder or None,
                    },
                    "recommended": "Check for another running MIMRY process, then retry.",
                }
            )
        except IndexOutsideCacheError as exc:
            return sanitize_data(
                {
                    "returncode": 2,
                    "error": {"code": "index_outside_cache", "message": str(exc)},
                    "recommended": "Run `mimry_preflight` or `mimry index` to rebuild it.",
                }
            )
        except UnsafeCachePathError as exc:
            return sanitize_data(
                {
                    "returncode": 2,
                    "error": {"code": "unsafe_cache_path", "message": str(exc)},
                }
            )
        except RootIdentityError as exc:
            return sanitize_data(
                {
                    "returncode": 2,
                    "error": {
                        "code": "root_identity_mismatch",
                        "message": str(exc),
                        "recorded_root": str(exc.recorded_root),
                        "current_root": str(exc.current_root),
                    },
                    "recommended": _root_identity_recommended(exc),
                }
            )

    @wraps(func)
    def guarded(*args, **kwargs):
        return run(args, kwargs, rebuild=False)

    return guarded


def _capture_command(func, args: SimpleNamespace) -> dict[str, Any]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        try:
            code = func(args)
        except UnsupportedIndexSchemaError as exc:
            print(f"MIMRY index requires a newer MIMRY client: {exc}", file=sys.stderr)
            payload = _unsupported_schema_error_payload(
                exc, root=_root(getattr(args, "root", None))
            )
            payload.update({"stdout": stdout.getvalue(), "stderr": stderr.getvalue()})
            return sanitize_data(payload)
        except IndexSchemaMigrationError:
            # Must stay before StateCorruptionError since it's a
            # subclass. Re-raised so _state_guard rebuilds and retries.
            raise
        except StateCorruptionError as exc:
            print(f"MIMRY state error: {exc}", file=sys.stderr)
            payload = _state_error_payload(exc, root=_root(getattr(args, "root", None)))
            payload.update({"stdout": stdout.getvalue(), "stderr": stderr.getvalue()})
            return sanitize_data(payload)
        except RootIdentityError as exc:
            print(str(exc), file=sys.stderr)
            return sanitize_data(
                {
                    "returncode": 2,
                    "stdout": stdout.getvalue(),
                    "stderr": stderr.getvalue(),
                    "error": {
                        "code": "root_identity_mismatch",
                        "message": str(exc),
                        "recorded_root": str(exc.recorded_root),
                        "current_root": str(exc.current_root),
                    },
                    "recommended": _root_identity_recommended(exc),
                }
            )
        except SystemExit as exc:
            # A CLI helper exited instead of returning. Keep its output.
            return sanitize_data(
                {
                    "returncode": exit_status(exc),
                    "stdout": stdout.getvalue(),
                    "stderr": stderr.getvalue(),
                    "error": {"code": "command_exited", "message": exit_message(exc)},
                }
            )
    return sanitize_data(
        {"returncode": int(code or 0), "stdout": stdout.getvalue(), "stderr": stderr.getvalue()}
    )


def _root(root: str | None) -> Path:
    return safe_root(Path(root or "."))


def _requires_text(param: str, noun: str, example: str):
    """Refuse a blank task or query as a usage error, before any work.

    It sits outside the index refresh, so a blank call changes nothing.
    """

    def decorate(func):
        @wraps(func)
        def guarded(*args, **kwargs):
            value = signature(func).bind_partial(*args, **kwargs).arguments.get(param)
            if isinstance(value, str) and not value.strip():
                return {
                    "returncode": 2,
                    "error": {
                        "code": f"empty_{param}",
                        "message": f"Give a {noun}, for example {example}",
                    },
                }
            return func(*args, **kwargs)

        return guarded

    return decorate


# Whether the running tool's refresh was refused by a read-only cache.
_CACHE_READ_ONLY: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "mimry_cache_read_only", default=False
)


def _index_operation(
    *, exclusive: bool = False, refresh: bool = False, read_only_retry: bool = False
):
    """Run a tool under the index lock, refreshing the index first.

    read_only_retry: when the cache refuses an exclusive call, run it
    again read-only under the shared lock. Only for a tool whose
    uncommitted writes are dropped when the call ends.
    """

    def decorate(func):
        func_signature = signature(func)

        @wraps(func)
        def guarded(*args, **kwargs):
            bound = func_signature.bind_partial(*args, **kwargs)
            root_path = _root(bound.arguments.get("root"))
            stats = None
            graph_error = None
            read_only = False
            if refresh:
                try:
                    stats = refresh_if_stale(root_path, include_missing=True)
                except PermissionError as exc:
                    # A read-only cache still answers from its index.
                    if not answers_from_read_only_cache(root_path, exc):
                        raise
                    read_only = True
                else:
                    try:
                        build_graph_first(root_path)
                    except Exception as exc:
                        # Graph health still shows what is left.
                        graph_error = str(exc)

            def run_locked(read_only: bool):
                token = _CACHE_READ_ONLY.set(read_only)
                try:
                    with active_index_pointer(root_path, exclusive=exclusive and not read_only):
                        return func(*args, **kwargs)
                finally:
                    _CACHE_READ_ONLY.reset(token)

            try:
                result = run_locked(read_only)
            except PermissionError as exc:
                if not (
                    read_only_retry and exclusive and not read_only and cache_write_denied(exc)
                ):
                    raise
                # The refresh passed, so the index is current: answer
                # read-only without the stale warning, as the CLI does.
                result = run_locked(True)
            if read_only and isinstance(result, dict):
                # Same key and wording as the preflight's warning.
                before = result.get("stdout") or ""
                result["stdout"] = "\n".join(filter(None, (READ_ONLY_CACHE_STALE_WARNING, before)))
            if stats is not None and isinstance(result, dict):
                if stats.get("set_up_worktree"):
                    result["set_up_worktree"] = True
                    result["reindexed"] = f"set up this worktree, indexed {stats['files']} files"
                elif stats.get("changes") is None:
                    result["reindexed"] = f"indexed {stats['files']} files"
                else:
                    result["reindexed"] = change_summary(stats)
            if graph_error is not None and isinstance(result, dict):
                result["graph_error"] = f"Could not build the graph first: {graph_error}"
            return result

        return guarded

    return decorate


def _status_payload_unchecked(root_path: Path, verify: bool = False) -> dict[str, Any]:
    ptr = load_pointer(root_path)
    if not ptr:
        return {"initialized": False, "root": str(root_path), "recommended": "Run `mimry init`."}
    fresh = index_freshness(root_path, ptr, verify=verify)
    idx = fresh["index_path"]
    files = fresh["files"]
    symbols = fresh["symbols"]
    changed = fresh["changed"]
    missing = fresh["missing"]
    state = fresh["state"]
    graph = graph_health(
        root_path,
        index_state=state,
        verified_hashes=fresh["verified_hashes"],
        native_paths=fresh.get("native_paths"),
    )
    payload = {
        "initialized": True,
        "root": str(root_path),
        "index_state": state,
        "last_indexed_at": ptr.get("lastIndexedAt"),
        "files_indexed": fresh["stored_totals"]["files"],
        "symbols_indexed": fresh["stored_totals"]["symbols"],
        "languages": language_counts(files, symbols),
        "changed_files": changed,
        "deleted_files": missing,
        "policy_excluded_stale_records": fresh["policy_excluded_count"],
        "index_path": str(idx),
        "graph": graph,
        "semantic": semantic_health(Path(idx), ptr.get("rootId"), expected_files=len(files)),
    }
    # Probe only when a refresh is needed, as `mimry status` does.
    if state == "stale" and not cache_writable():
        payload["cache_read_only"] = True
        payload["stdout"] = READ_ONLY_CACHE_STALE_WARNING
    return payload


def _status_payload(root_path: Path, verify: bool = False) -> dict[str, Any]:
    try:
        with active_index_pointer(root_path):
            return _status_payload_unchecked(root_path, verify)
    except UnsupportedIndexSchemaError as exc:
        return _unsupported_schema_error_payload(exc, root=root_path)
    except IndexSchemaMigrationError:
        # Must precede StateCorruptionError: it is a subclass. Re-raised
        # so _state_guard rebuilds the index and retries the tool.
        raise
    except StateCorruptionError as exc:
        return _state_error_payload(exc, root=root_path)


@tool
@_state_guard
def mimry_list_adapters(active_only: bool = False) -> dict[str, Any]:
    """List active and planned MIMRY adapter plugins.

    Used for coding-agent routing.
    """
    return {"adapters": list_adapters(include_planned=not active_only)}


@tool
@_state_guard
def mimry_status(root: str | None = None, verify: bool = False) -> dict[str, Any]:
    """Return MIMRY initialization and index freshness for a root.

    Freshness trusts unchanged file metadata, like git; ``verify``
    re-hashes every file.
    """
    return _status_payload(_root(root), verify)


@tool
@_state_guard
def mimry_reindex(root: str | None = None, full: bool = False) -> dict[str, Any]:
    """Rebuild the local MIMRY index for a root.

    ``full`` re-parses unchanged files too.
    """
    root_path = _root(root)
    stats = write_index(root_path, require(root_path, validate=False), full=full)
    # Counts, not path lists: a branch switch can change thousands of
    # files.
    changes = stats.get("changes")
    stats["changes"] = (
        {kind: len(paths) for kind, paths in changes.items()} if changes is not None else None
    )
    return {"root": str(root_path), **stats}


@tool
@_state_guard
def mimry_init(
    root: str | None = None,
    root_type: str = "repo",
    skip_graph: bool = False,
) -> dict[str, Any]:
    """Initialize MIMRY metadata for a root."""
    root_path = _root(root)
    payload = _capture_command(
        run_init, SimpleNamespace(root=str(root_path), root_type=root_type, skip_graph=skip_graph)
    )
    payload["status"] = _status_payload(root_path)
    return payload


@tool
@_state_guard
def mimry_refresh(root: str | None = None) -> dict[str, Any]:
    """Run MIMRY index, semantic index, then status."""
    root_path = _root(root)
    payload = _capture_command(run_refresh, SimpleNamespace(root=str(root_path)))
    payload["status"] = _status_payload(root_path)
    return payload


@tool
@_state_guard
@_requires_text("query", "task", '"fix the login timeout"')
def mimry_preflight(
    query: str,
    root: str | None = None,
    force_refresh: bool = False,
    semantic: bool = False,
    files: list[str] | None = None,
) -> dict[str, Any]:
    """Fast readiness check and task context, matching CLI preflight.

    ``files`` are paths the task names. The pack then shows the files
    around them, and ``files_not_found`` lists the paths not indexed.
    """
    root_path = _root(root)
    raw_query = query
    query = sanitize_query(query)
    args = SimpleNamespace(
        root=str(root_path),
        task=raw_query,
        force_refresh=force_refresh,
        semantic=semantic,
        files=files,
    )
    payload = _capture_command(run_preflight, args)
    status = _status_payload(root_path)
    payload.update(
        {
            "query": redact_sensitive_text(query),
            "tests": getattr(args, "tests", []),
            "mimry_version": __version__,
            "root": str(root_path),
            "context_path": str(task_context_file(root_path, query)),
            "latest_path": str(context_file(root_path)),
            "initialized": status.get("initialized"),
            "index_state": status.get("index_state"),
            "status": status,
            # Ranked files, each with the evidence for its rank (#647).
            "results": sanitize_data(
                [
                    {
                        "path": row["path"],
                        "score": row.get("score"),
                        "reason": row["reason"],
                        "evidence": row.get("evidence", []),
                    }
                    for row in getattr(args, "context_rows", [])
                ]
            ),
        }
    )
    if files:
        payload["files_not_found"] = getattr(args, "files_not_found", [])
    return payload


@tool
@_state_guard
@_requires_text("query", "query", '"login timeout"')
@_index_operation(refresh=True)
def mimry_find(
    query: str,
    root: str | None = None,
    limit: int = 10,
    semantic: bool = False,
    languages: list[str] | None = None,
    path_globs: list[str] | None = None,
    exclude_globs: list[str] | None = None,
    offset: int | None = None,
    snippets: bool = False,
    snippet_lines: int = 8,
    snippet_chars: int = 800,
    snippet_total_lines: int = 40,
    snippet_total_chars: int = 4000,
) -> dict[str, Any]:
    """Search files, optionally with bounded live-source snippets.

    Pass offset=0 on page one.
    """
    root_path = _root(root)
    raw_query = query
    query = sanitize_query(query)
    ptr = require(root_path)
    try:
        rows = find_rows(
            Path(ptr["indexPath"]),
            query,
            limit,
            root=root_path,
            root_id=ptr.get("rootId"),
            semantic=semantic,
            languages=languages,
            path_globs=path_globs,
            exclude_globs=exclude_globs,
            offset=offset,
        )
    except ValueError as exc:
        return {
            "returncode": 2,
            "error": {"code": "invalid_search_scope", "message": str(exc)},
        }
    if snippets:
        try:
            rows = with_source_snippets(
                rows,
                root=root_path,
                pointer=ptr,
                query=query,
                lines_per_result=snippet_lines,
                chars_per_result=snippet_chars,
                total_lines=snippet_total_lines,
                total_chars=snippet_total_chars,
            )
        except ValueError as exc:
            return {
                "returncode": 2,
                "error": {"code": "invalid_snippet_limits", "message": str(exc)},
            }
    record_query(root_path, query, [row["path"] for row in rows], lookup=raw_query)
    payload = {
        "query": redact_sensitive_text(query),
        "root": str(root_path),
        "results": sanitize_data(rows),
        "scope": {
            "languages": languages or [],
            "path_globs": path_globs or [],
            "exclude_globs": exclude_globs or [],
            "offset": 0 if offset is None else offset,
            "pagination_requested": offset is not None,
            "limit": limit,
        },
    }
    if semantic:
        payload["semantic"] = semantic_health(Path(ptr["indexPath"]), ptr.get("rootId"))
    if not rows:
        payload["message"] = f'No files match "{payload["query"]}".'
    return payload


@tool
@_state_guard
@_requires_text("query", "query", '"login timeout"')
@_index_operation(refresh=True)
def mimry_semantic(query: str, root: str | None = None, limit: int = 10) -> dict[str, Any]:
    """Local-only semantic search over bounded MIMRY chunks."""
    root_path = _root(root)
    query = sanitize_query(query)
    ptr = require(root_path)
    idx = Path(ptr["indexPath"])
    rows, health = semantic_rows(idx, ptr.get("rootId"), query, limit)
    payload = {
        "query": redact_sensitive_text(query),
        "root": str(root_path),
        "semantic": health,
        "results": sanitize_data(rows),
    }
    if not rows:
        payload["message"] = f'No files match "{payload["query"]}".'
    return payload


@tool
@_state_guard
@_requires_text("query", "query", '"login timeout"')
@_index_operation(refresh=True)
def mimry_related(query: str, root: str | None = None, limit: int = 10) -> dict[str, Any]:
    """Return files related to a query by graph-aware ranking."""
    root_path = _root(root)
    query = sanitize_query(query)
    ptr = require(root_path)
    rows = find_rows(
        Path(ptr["indexPath"]), query, limit, True, root=root_path, root_id=ptr.get("rootId")
    )
    payload = {
        "query": redact_sensitive_text(query),
        "root": str(root_path),
        "results": sanitize_data(rows),
    }
    if not rows:
        payload["message"] = f'No files match "{payload["query"]}".'
    return payload


@tool
@_state_guard
@_requires_text("query", "task", '"fix the login timeout"')
@_index_operation(refresh=True)
def mimry_route(query: str, root: str | None = None, limit: int = 8) -> dict[str, Any]:
    """Recommend an agent/role and supporting context for a task.

    Covers context packs, files, risk gates, and verification.
    """
    root_path = _root(root)
    ptr = require(root_path)
    return sanitize_data(route_payload(root_path, ptr, sanitize_query(query), limit=limit))


@tool
@_state_guard
@_requires_text("query", "task", '"fix the login timeout"')
@_index_operation(refresh=True)
def mimry_brief(query: str, agent: str, root: str | None = None, limit: int = 8) -> dict[str, Any]:
    """Write a role-aware MIMRY agent brief.

    Returns its path plus the route payload.
    """
    root_path = _root(root)
    query = sanitize_query(query)
    ptr = require(root_path)
    path, payload = write_brief(root_path, ptr, query, agent, limit=limit)
    return sanitize_data(
        {
            "query": redact_sensitive_text(query),
            "root": str(root_path),
            "agent": payload["agent"],
            "output": str(path),
            "payload": payload,
        }
    )


@tool
@_state_guard
@_requires_text("name", "name", '"parse_config"')
@_index_operation(refresh=True)
def mimry_symbol(
    name: str,
    root: str | None = None,
    relations: str | None = None,
    depth: int = 1,
    file: str | None = None,
    line: int | None = None,
    source: bool = False,
) -> dict[str, Any]:
    """Search indexed symbols by name, falling back to file names.

    relations "callers" or "callees" follows calls, depth 1 to 3. file
    and line pick one symbol when several share the name (file may end
    in ":N"). source adds the symbol's live code, capped at 150 lines,
    and its direct callers; not with relations.
    """
    root_path = _root(root)
    name = sanitize_query(name)
    if source and relations is not None:
        return {
            "returncode": 2,
            "error": {
                "code": "invalid_arguments",
                "message": "source cannot be combined with relations",
            },
        }
    if relations is None:
        ptr = require(root_path)
        matches = symbol_matches(ptr, name)
        payload = {"name": name, "root": str(root_path), "symbols": matches}
        answer = symbol_source(root_path, ptr, name, file, line) if source else None
        if answer is not None:
            payload.update(_source_fields(answer))
        if not matches:
            message = oversized_message(root_path, ptr, name) or f'No symbols match "{name}".'
            payload["error"] = {"code": "unknown_symbol", "message": message}
        return sanitize_data(payload)
    if relations not in CALL_DIRECTIONS:
        return {
            "returncode": 2,
            "error": {
                "code": "invalid_relations",
                "message": 'relations must be "callers" or "callees"',
            },
        }
    if depth not in (1, 2, 3):
        return {
            "returncode": 2,
            "error": {"code": "invalid_depth", "message": "depth must be 1, 2 or 3"},
        }
    if line is not None and line < 1:
        return {
            "returncode": 2,
            "error": {"code": "invalid_line", "message": "line must be 1 or more"},
        }
    ptr = require(root_path)
    payload = calls_payload(root_path, ptr, name, relations, depth, file, line)
    return sanitize_data({**payload, "root": str(root_path)})


def _source_fields(answer: dict) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    if answer["error"]:
        fields["error"] = answer["error"]
    elif answer["ambiguous"]:
        fields["ambiguous"] = True
        fields["candidates"] = [
            {k: c[k] for k in ("name", "kind", "path", "line")} for c in answer["candidates"]
        ]
    else:
        fields["source"] = answer["source"]
    if answer["callers"] is not None:
        fields["callers"] = answer["callers"]
    return fields


@tool
@_state_guard
@_requires_text("query", "task", '"fix the login timeout"')
@_index_operation(refresh=True)
def mimry_context(query: str, root: str | None = None, semantic: bool = False) -> dict[str, Any]:
    """Generate a MIMRY context pack.

    Returns its path plus the selected files.
    """
    root_path = _root(root)
    raw_query = query
    query = sanitize_query(query)
    ptr = require(root_path)
    rows, pack_path = write_context_pack(
        root_path, ptr, raw_query, semantic=semantic, read_only=_CACHE_READ_ONLY.get()
    )
    return sanitize_data(
        {
            "query": redact_sensitive_text(query),
            "root": str(root_path),
            "output": str(pack_path),
            "latest_path": str(context_file(root_path)),
            "files": rows,
        }
    )


@tool
@_state_guard
@_requires_text("query", "task", '"fix the login timeout"')
@_index_operation(refresh=True)
def mimry_explain(query: str, root: str | None = None, limit: int = 5) -> dict[str, Any]:
    """Explain the top files and symbols for a task.

    Includes graph evidence and verification hints.
    """
    return sanitize_data(explain_payload(_root(root), query, limit))


@tool
@_state_guard
@_index_operation(refresh=True)
def mimry_path(source: str, target: str, root: str | None = None) -> dict[str, Any]:
    """Find a relationship path between two files/symbols/queries."""
    root_path = _root(root)
    found: list[dict] = []
    payload = _capture_command(
        lambda args: run_path(args, found),
        SimpleNamespace(
            root=str(root_path), source=sanitize_query(source), target=sanitize_query(target)
        ),
    )
    if found:
        payload.update(sanitize_data(path_payload(found[0])))
    return payload


@tool
@_state_guard
@_index_operation(refresh=True)
def mimry_impact(
    target: str | None = None,
    file: str | None = None,
    changed: bool = False,
    depth: int = 3,
    root: str | None = None,
    line: int | None = None,
    base: str | None = None,
) -> dict[str, Any]:
    """What a change touches: callers, importers, referencing files and
    tests to run.

    target is a symbol name (file picks one when several share it, and
    line picks by the line it starts on or spans) or a repo-relative
    file path. changed=True uses the working tree against HEAD instead.
    base=REF uses the working tree against the merge base of REF and
    HEAD instead, uncommitted work included.
    depth is 1 to 5, how many calls back to follow.
    """
    if not 1 <= depth <= IMPACT_MAX_DEPTH:
        return {
            "returncode": 2,
            "error": {"code": "invalid_depth", "message": "depth must be 1 to 5"},
        }
    if line is not None and line < 1:
        return {
            "returncode": 2,
            "error": {"code": "invalid_line", "message": "line must be 1 or more"},
        }
    root_path = _root(root)
    ptr = require(root_path)
    payload = impact_payload(
        root_path,
        ptr,
        target=sanitize_query(target) if target else None,
        file=sanitize_query(file) if file else None,
        changed=changed,
        depth=depth,
        line=line,
        base=sanitize_query(base) if base is not None else None,
    )
    return sanitize_data(payload)


@tool
@_state_guard
@_requires_text("file", "file path", '"src/app.py"')
@_index_operation(refresh=True)
def mimry_outline(file: str, root: str | None = None) -> dict[str, Any]:
    """A file's symbols in line order, nested by line span, with their
    line ranges. Read from the index; the file itself is not opened.
    """
    root_path = _root(root)
    ptr = require(root_path)
    return sanitize_data(outline_payload(root_path, ptr, sanitize_query(file)))


@tool
@_state_guard
@_index_operation(refresh=True)
def mimry_why(
    surface: str, query: str, root: str | None = None, limit: int = 25
) -> dict[str, Any]:
    """Explain why a file or symbol ranked for a task query."""
    return sanitize_data(why_payload(_root(root), surface, query, limit))


@tool
@_state_guard
@_requires_text("query", "query", '"share extension removed"')
@_index_operation(exclusive=True, refresh=True, read_only_retry=True)
def mimry_history(
    query: str, limit: int = 10, root: str | None = None, refs: list[str] | None = None
) -> dict[str, Any]:
    """Find the commits that added, removed or renamed matching files.

    Reads the commit history MIMRY keeps in the index. limit is how many
    commits to return, newest first among equal matches. refs, such as
    a branch or tag, adds for each commit whether it is in that ref.
    """
    if limit < 1:
        return {
            "returncode": 2,
            "error": {"code": "invalid_limit", "message": "limit must be 1 or more"},
        }
    root_path = _root(root)
    ptr = require(root_path)
    read_only = _CACHE_READ_ONLY.get()
    idx = Path(ptr["indexPath"])
    con = connect_read_only(idx) if read_only else connect(idx)
    try:
        payload = history_payload(
            con, root_path, sanitize_query(query), limit, read_only=read_only, refs=refs
        )
    finally:
        con.close()
    return sanitize_data(payload)


@tool
@_state_guard
@_index_operation(exclusive=True)
def mimry_feedback(
    query: str,
    root: str | None = None,
    context: str | None = None,
    suggested: list[str] | None = None,
    opened: list[str] | None = None,
    changed: list[str] | None = None,
    missed: list[str] | None = None,
    ignored: list[str] | None = None,
    verification: str | list[dict[str, str]] | None = None,
    outcome: Literal["passed", "failed", "blocked", "partial", "unknown"] = "unknown",
    notes: str | None = None,
) -> dict[str, Any]:
    """Record local agent usage feedback for future ranking."""
    root_path = _root(root)
    ptr = require(root_path)
    idx = Path(ptr["indexPath"])
    args = SimpleNamespace(
        query=query,
        context=context,
        suggested=suggested,
        opened=opened,
        changed=changed,
        missed=missed,
        ignored=ignored,
        verification=verification,
        outcome=outcome,
        notes=notes,
        from_json=None,
    )
    payload = feedback_payload_from_args(root_path, args)
    if not payload["query"]:
        return {"returncode": 2, "error": "Feedback requires query."}
    row = record_feedback(idx, ptr["rootId"], payload, lock=False)
    return {"returncode": 0, "root": str(root_path), "feedback": row}


def _digest_payload_unchecked(root_path: Path) -> dict[str, Any]:
    """Compute canonical digest for a root's active index generation."""
    ptr = load_pointer(root_path)
    if not ptr:
        return {
            "returncode": 2,
            "initialized": False,
            "root": str(root_path),
            "error": {
                "code": "uninitialized",
                "message": "MIMRY is not initialized here. Run `mimry init` first.",
            },
            "recommended": "Run `mimry init` to initialize MIMRY.",
        }
    idx = Path(ptr["indexPath"])
    root_id = ptr.get("rootId")
    digest = canonical_digest(idx, root_id)
    return {
        "returncode": 0,
        "root": str(root_path),
        "canonical_state": {
            "digest": digest,
            "schema_version": GENERATION_SCHEMA_VERSION,
            "note": (
                "These fields are deterministic and reproducible across repositories with"
                " identical content."
            ),
        },
        "operational_metadata": {
            "generation_id": ptr.get("generationId"),
            "root_id": root_id,
            "index_path": str(idx),
            "note": "These fields vary between runs and are not part of the canonical digest.",
        },
    }


def _digest_payload(root_path: Path) -> dict[str, Any]:
    """Digest, with errors for missing, outdated, or corrupt indexes."""
    try:
        with active_index_pointer(root_path):
            return _digest_payload_unchecked(root_path)
    except UnsupportedIndexSchemaError as exc:
        return _unsupported_schema_error_payload(exc, root=root_path)
    except IndexSchemaMigrationError:
        # Re-raised so _state_guard can rebuild the index and retry.
        raise
    except StateCorruptionError as exc:
        return _state_error_payload(exc, root=root_path)


@tool
@_state_guard
def mimry_digest(root: str | None = None) -> dict[str, Any]:
    """Return an index generation's canonical semantic digest.

    Includes its state metadata.
    """
    return _digest_payload(_root(root))


def _plan_read(operation) -> dict[str, Any]:
    """Return one stable read-only MCP envelope, hiding local paths."""
    try:
        return {"returncode": 0, **operation()}
    except InvalidPlanError as exc:
        return {
            "returncode": 2,
            "valid": False,
            "errors": [{"code": error.code, "message": error.message} for error in exc.errors],
        }
    except PlanError as exc:
        return {"returncode": 2, "error": {"code": "plan_error", "message": str(exc)}}


@tool
@_state_guard
def mimry_plan_tree(plan_id: str, root: str | None = None) -> dict[str, Any]:
    """Return a plan tree as canonical JSON plus projections.

    The terminal and Markdown projections are deterministic.
    """
    return _plan_read(
        lambda: {
            "plan": canonical_plan(plan := PlanStore(_root(root)).load(plan_id)),
            "terminal": render_terminal(plan),
            "markdown": render_markdown(plan),
        }
    )


@tool
@_state_guard
def mimry_plan_check(plan_id: str, root: str | None = None) -> dict[str, Any]:
    """Validate a stored plan tree without changing it."""
    return _plan_read(
        lambda: {
            "plan_id": PlanStore(_root(root)).load(plan_id)["planId"],
            "valid": True,
            "errors": [],
        }
    )


@tool
@_state_guard
def mimry_plan_digest(plan_id: str, root: str | None = None) -> dict[str, Any]:
    """Return the canonical semantic SHA-256 for a stored plan tree."""
    return _plan_read(
        lambda: {"plan_id": plan_id, "digest": plan_digest(PlanStore(_root(root)).load(plan_id))}
    )


@tool
@_state_guard
def mimry_plan_list(root: str | None = None) -> dict[str, Any]:
    """Return the deterministic local plan inventory for a root."""
    return _plan_read(lambda: {"plans": PlanStore(_root(root)).list()})
