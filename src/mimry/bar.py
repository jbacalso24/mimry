"""What the Claude Code status bar shows: ``mimry stats --bar``.

The bar (``plugins/mimry-bar``) runs this after a turn and draws the
answer. Everything comes from the index and the session logs the hooks
already write; nothing is estimated.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from .savings import SAVINGS_LOG
from .session import FILE_LOG, QUERY_LOG, SEARCH_LOG, _read_rows, _state_dir
from .storage import load_pointer

TOP_FILES = 5


def _index(root: Path) -> dict[str, Any]:
    from .freshness import index_freshness

    empty = {"changed": 0, "files": 0, "updated": None}

    try:
        ptr = load_pointer(root)
        if not ptr:
            return {"state": "not set up", **empty}
        fresh = index_freshness(root, ptr)
    except Exception:
        # Whatever cannot be read is what `mimry doctor` explains.
        return {"state": "damaged", **empty}
    if fresh["state"] == "missing":
        return {"state": "not indexed", **empty}
    updated = ptr.get("lastIndexedAt")
    return {
        "state": "stale" if fresh["state"] == "stale" else "fresh",
        "changed": len({*fresh["changed"], *fresh["missing"]}),
        "files": len(fresh["files"]),
        "updated": _local_time(updated) if updated else None,
    }


def _local_time(stamp: str) -> str:
    """``14:32`` today, ``Dec 27`` before that, in local time.

    The bar redraws only after a turn, so "2m ago" would go wrong.
    """
    when = datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone()
    today = when.date() == datetime.now().date()
    return when.strftime("%H:%M") if today else f"{when.strftime('%b')} {when.day}"


def _task(state: Path, session: str) -> dict[str, Any]:
    def mine(name: str) -> list[dict[str, Any]]:
        return [row for row in _read_rows(state / name) if row.get("session") == session]

    searches = mine(SEARCH_LOG)
    shown = [row for row in searches if row.get("kind") == "shown"]
    # Only edits made after an answer: before it MIMRY had no say. A new
    # file could not have been named, so it does not count either.
    first: dict[str, str] = {}
    created: set[str] = set()
    for row in mine(FILE_LOG):
        if row.get("action") != "changed":
            continue
        path = str(row.get("path"))
        if row.get("new") and path not in first:
            created.add(path)
        if path not in created:
            first.setdefault(path, str(row.get("time")))
    edited = hits = 0
    for path, when in first.items():
        before = [row.get("paths") or [] for row in shown if str(row.get("time")) <= when]
        if before:
            edited += 1
            hits += any(path in paths for paths in before)
    queries = mine(QUERY_LOG)
    last = queries[-1] if queries else {}
    return {
        "mimry": sum(row.get("kind") == "mimry" for row in searches),
        "grep": sum(row.get("kind") == "grep" for row in searches),
        "answered": sum(row.get("answered") or 0 for row in mine(SAVINGS_LOG)),
        "edited": edited,
        "hits": hits,
        "query": last.get("query"),
        "top": (last.get("shown") or [])[:TOP_FILES],
        "context": last.get("context"),
    }


def bar_report(root: Path, session: str) -> dict[str, Any]:
    state = _state_dir(root)
    return {
        "root": str(root),
        "index": _index(root),
        "task": _task(state, session) if state is not None and session else None,
    }
