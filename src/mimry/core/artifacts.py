from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
from collections import Counter, defaultdict, deque
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..intent import (
    apply_intent_adjustment,
    intent_terms,
    is_test_file,
    location_terms,
    matching_tokens,
    query_terms,
    text_terms,
)
from ..paths import graph_output_dir
from ..security import (
    markdown_inline,
    path_has_ignored_part,
    stat_identity,
    text_mentions_ignored_path,
)
from ..state import parse_json_bytes
from .resolve import BY_RANK, SYMBOL_KIND_PRIORITY, call_family

GRAPH_ARTIFACT_FILES = ("graph.json", "GRAPH_REPORT.md", "manifest.json")


def artifact_dir(root: Path) -> Path:
    """Return the graph artifact directory."""
    return graph_output_dir(root)


def _iso_mtime(path: Path) -> str | None:
    if not path.exists():
        return None
    return datetime.fromtimestamp(path.stat().st_mtime, tz=UTC).isoformat()


def _load_json(path: Path) -> Any:
    try:
        return parse_json_bytes(path.read_bytes())
    except (OSError, json.JSONDecodeError):
        return None


def _safe_regular_sha256(path: Path) -> str | None:
    """Hash a stable regular-file descriptor; reject pathname races."""

    try:
        before = path.lstat()
        if stat.S_ISLNK(before.st_mode) or not stat.S_ISREG(before.st_mode):
            return None
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
        try:
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (
                before.st_dev,
                before.st_ino,
            ):
                return None
            digest = hashlib.sha256()
            while chunk := os.read(fd, 65536):
                digest.update(chunk)
            after = os.fstat(fd)
            current = path.lstat()
            opened_id = stat_identity(opened)
            after_id = stat_identity(after)
            current_id = stat_identity(current)
            if after_id != opened_id or current_id != opened_id:
                return None
            return digest.hexdigest()
        finally:
            os.close(fd)
    except OSError:
        return None


def graph_path(root: Path) -> Path:
    return artifact_dir(root) / "graph.json"


def report_path(root: Path) -> Path:
    return artifact_dir(root) / "GRAPH_REPORT.md"


def manifest_path(root: Path) -> Path:
    return artifact_dir(root) / "manifest.json"


def _filtered_graph(graph: dict) -> dict:
    nodes = graph.get("nodes") or []
    retained_nodes = [
        node for node in nodes if not path_has_ignored_part(node_source_file(node) or "")
    ]
    retained_ids = {str(node.get("id")) for node in retained_nodes if node.get("id") is not None}
    edge_key = "links" if "links" in graph else "edges"
    retained_edges = []
    for edge in graph.get(edge_key) or []:
        # MIMRY's own edges pass the first check, without the call.
        if edge.get("source") in retained_ids and edge.get("target") in retained_ids:
            retained_edges.append(edge)
            continue
        source, target = _edge_endpoints(edge)
        if source in retained_ids and target in retained_ids:
            retained_edges.append(edge)
    return {**graph, "nodes": retained_nodes, edge_key: retained_edges}


def load_graph(root: Path) -> dict:
    path = graph_path(root)
    if not path.exists():
        return {}
    graph = _load_json(path)
    return _filtered_graph(graph) if isinstance(graph, dict) else {}


def graph_available(root: Path) -> bool:
    g = load_graph(root)
    return bool(g.get("nodes"))


def _report_freshness_lines(path: Path) -> dict[str, str | None]:
    if not path.exists():
        return {"report_title": None, "built_from_commit": None}
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {"report_title": None, "built_from_commit": None}
    title = lines[0].strip() if lines else None
    built_from_commit = None
    for line in lines:
        if line.startswith("- Built from commit:"):
            built_from_commit = line.split(":", 1)[1].strip().strip("`")
            break
    if title and text_mentions_ignored_path(title):
        title = None
    if built_from_commit and text_mentions_ignored_path(built_from_commit):
        built_from_commit = None
    return {"report_title": title, "built_from_commit": built_from_commit}


def graph_health(
    root: Path,
    *,
    index_state: str | None = None,
    verified_hashes: dict[str, str] | None = None,
    native_paths: dict[str, Path] | None = None,
) -> dict[str, Any]:
    """Return cheap graph artifact health without invoking the graph
    engine or changing ranking.

    ``verified_hashes`` maps rel paths to content hashes that index
    freshness just proved from verified snapshots of ``root /
    rel_path``; they stand in for a second read of the same file. Paths
    without one are hashed here as before. ``native_paths`` maps
    canonical (NFC) rel paths to their on-disk spelling where the two
    differ, as index freshness found them.
    """
    verified_hashes = verified_hashes or {}
    native_paths = native_paths or {}
    out = artifact_dir(root)
    graph_p = graph_path(root)
    report_p = report_path(root)
    manifest_p = manifest_path(root)
    raw_graph = _load_json(graph_p) if graph_p.exists() else None
    raw_graph = raw_graph if isinstance(raw_graph, dict) else {}
    ignored_artifact_sources = sorted(
        {
            source
            for node in raw_graph.get("nodes") or []
            if (source := node_source_file(node)) and path_has_ignored_part(source)
        }
    )
    graph = _filtered_graph(raw_graph)
    manifest = _load_json(manifest_p) if manifest_p.exists() else None
    manifest_entries = manifest if isinstance(manifest, dict) else {}

    ignored_manifest_sources = sorted(
        rel_path
        for rel_path in manifest_entries
        if isinstance(rel_path, str) and path_has_ignored_part(rel_path)
    )
    missing_sources: list[str] = []
    stale_sources: list[str] = []
    for rel_path, info in manifest_entries.items():
        if not isinstance(rel_path, str) or rel_path.startswith(".mimry/"):
            continue
        if path_has_ignored_part(rel_path):
            continue
        source = native_paths.get(rel_path, root / rel_path)
        if not source.exists():
            missing_sources.append(rel_path)
            continue
        if isinstance(info, dict):
            expected_hash = info.get("mimry_sha256")
            if isinstance(expected_hash, str) and expected_hash:
                actual_hash = verified_hashes.get(rel_path) or _safe_regular_sha256(source)
                if actual_hash != expected_hash:
                    stale_sources.append(rel_path)
                continue
            if isinstance(info.get("mtime"), int | float):
                try:
                    source_mtime = source.stat().st_mtime
                except OSError:
                    stale_sources.append(rel_path)
                    continue
                # Compatibility fallback for manifests generated before
                # MIMRY added content hashes. New manifests never depend
                # on timestamp precision for freshness.
                if abs(source_mtime - float(info["mtime"])) > 1e-6:
                    stale_sources.append(rel_path)

    graph_exists = graph_p.exists()
    report_exists = report_p.exists()
    manifest_exists = manifest_p.exists()
    artifact_missing = not graph_exists or not report_exists or not manifest_exists
    source_stale = bool(missing_sources or stale_sources)
    policy_stale = bool(ignored_artifact_sources or ignored_manifest_sources)
    possibly_stale = source_stale or policy_stale or index_state not in (None, "current")
    status = "missing" if artifact_missing else ("stale" if possibly_stale else "current")

    report_info = _report_freshness_lines(report_p)
    return {
        "status": status,
        "output_dir": str(out),
        "graph_path": str(graph_p),
        "graph_exists": graph_exists,
        "graph_generated_at": _iso_mtime(graph_p),
        "graph_nodes": len(graph.get("nodes") or []),
        "graph_edges": len(graph.get("links") or graph.get("edges") or []),
        "report_path": str(report_p),
        "report_exists": report_exists,
        "report_generated_at": _iso_mtime(report_p),
        "report_title": report_info["report_title"],
        "built_from_commit": report_info["built_from_commit"],
        "manifest_path": str(manifest_p),
        "manifest_exists": manifest_exists,
        "manifest_generated_at": _iso_mtime(manifest_p),
        "manifest_entries": len(manifest_entries),
        "source_stale": source_stale,
        "source_changed_files": stale_sources,
        "source_missing_files": missing_sources,
        # Report only a count. Status is an agent-facing output and must
        # not disclose paths that policy intentionally excludes from
        # agent context.
        "policy_filtered_source_count": len(
            set(ignored_artifact_sources + ignored_manifest_sources)
        ),
        "index_state": index_state,
        "possibly_stale": possibly_stale,
    }


def node_source_file(node: dict) -> str | None:
    src = node.get("source_file") or node.get("path")
    if isinstance(src, str) and src:
        return src
    return None


def _edge_endpoints(edge: dict) -> tuple[str | None, str | None]:
    source = edge.get("source") or edge.get("from")
    target = edge.get("target") or edge.get("to")
    return (str(source) if source else None, str(target) if target else None)


def _edge_relation(edge: dict) -> str:
    return str(edge.get("relation") or edge.get("type") or "relates")


def edge_confidence(edge: dict) -> str:
    """INFERRED when the graph marks the edge so, otherwise EXTRACTED.

    Same reading as core/report.py: only an explicit INFERRED counts.
    """
    return "INFERRED" if edge.get("confidence") == "INFERRED" else "EXTRACTED"


def _node_text(node: dict) -> str:
    return " ".join(
        str(node.get(k, ""))
        for k in ("id", "label", "norm_label", "source_file", "path", "type", "kind", "file_type")
    ).lower()


def surface_matches(root: Path, query: str, limit: int = 5) -> list[dict]:
    """Resolve a file/symbol/query to graph nodes.

    Uses artifact text only.
    """
    g = load_graph(root)
    terms = query_terms(query)
    if not terms:
        return []
    matches = []
    for node in g.get("nodes") or []:
        text = _node_text(node)
        score = 0
        for term in terms:
            if term in text:
                score += 10
                if term in str(node.get("label", "")).lower():
                    score += 20
                if term in str(node.get("source_file") or node.get("path") or "").lower():
                    score += 15
                if term == str(node.get("id", "")).lower():
                    score += 25
        if score:
            matches.append(
                {
                    "id": str(node.get("id")),
                    "label": str(node.get("label") or node.get("id")),
                    "path": node_source_file(node) or "?",
                    "line": node.get("line"),
                    "score": score,
                    "node": node,
                }
            )
    return sorted(matches, key=lambda m: (-m["score"], m["path"], m["label"]))[:limit]


def surface_evidence(root: Path, surface: str, max_items: int = 6) -> dict[str, Any]:
    """Graph nodes matching a file or symbol surface, and the edges that
    touch them.

    ``nodes`` and ``edges`` are capped at ``max_items`` each;
    ``node_count`` and ``edge_count`` are the full totals.
    """
    g = load_graph(root)
    nodes = g.get("nodes") or []
    links = g.get("links") or g.get("edges") or []
    surface_lower = surface.lower()
    matched_ids: set[str] = set()
    matched: list[dict] = []
    for node in nodes:
        src = node_source_file(node) or ""
        label = str(node.get("label") or node.get("id"))
        if (
            surface_lower in src.lower()
            or surface_lower in label.lower()
            or surface_lower == str(node.get("id", "")).lower()
        ):
            matched_ids.add(str(node.get("id")))
            matched.append({"label": label, "path": src or "?"})
    id_to_node = {str(n.get("id")): n for n in nodes if n.get("id")}
    edges: list[dict] = []
    for edge in links:
        source, target = _edge_endpoints(edge)
        if source not in matched_ids and target not in matched_ids:
            continue
        s = id_to_node.get(source or "", {})
        t = id_to_node.get(target or "", {})
        edges.append(
            {
                "source": str(s.get("label") or source),
                "relation": _edge_relation(edge),
                "target": str(t.get("label") or target),
            }
        )
    return {
        "nodes": matched[:max_items],
        "node_count": len(matched),
        "edges": edges[:max_items],
        "edge_count": len(edges),
    }


# How many relationships a path may use. Past this the search gives up.
MAX_PATH_HOPS = 6


def shortest_path(
    root: Path, source_query: str, target_query: str, max_hops: int = MAX_PATH_HOPS
) -> dict:
    """Find a shortest relationship path in graph artifacts.

    Missing edges are never inferred.
    """
    g = load_graph(root)
    nodes = g.get("nodes") or []
    links = g.get("links") or g.get("edges") or []
    id_to_node = {str(n.get("id")): n for n in nodes if n.get("id")}
    # An exact file path or symbol name means exactly that surface.
    # Fuzzy term matching would also accept any file sharing "src" or
    # ".py" with it, and the search would stop at whichever of those it
    # happened to reach first.
    source_exact = _exact_surface_matches(nodes, source_query)
    target_exact = _exact_surface_matches(nodes, target_query)
    source_matches = source_exact or surface_matches(root, source_query, limit=5)
    target_matches = target_exact or surface_matches(root, target_query, limit=5)
    # Several exact matches mean the name is ambiguous, and the path
    # uses one of them without saying which unless the caller asks.
    ambiguous = {"source": len(source_exact) > 1, "target": len(target_exact) > 1}

    def answer(found: bool, steps: list[dict]) -> dict:
        return {
            "found": found,
            "source_matches": source_matches,
            "target_matches": target_matches,
            "ambiguous": ambiguous,
            "steps": steps,
        }

    if not source_matches or not target_matches:
        return answer(False, [])

    # A fuzzy target can also match the source itself; that is not a
    # path to it.
    target_ids = {m["id"] for m in target_matches} - {m["id"] for m in source_matches}
    if not target_ids:
        return answer(False, [])
    adjacency: dict[str, list[tuple[str, dict]]] = defaultdict(list)
    for edge in links:
        source, target = _edge_endpoints(edge)
        if not source or not target:
            continue
        adjacency[source].append((target, edge))
        adjacency[target].append((source, {**edge, "relation": "reverse " + _edge_relation(edge)}))

    # One breadth-first search from every source at once finds the
    # shortest path overall.
    queue = deque((m["id"], m["id"], []) for m in source_matches)
    seen = {m["id"] for m in source_matches}
    while queue:
        node_id, start_id, path_edges = queue.popleft()
        if node_id in target_ids:
            steps = []
            current = start_id
            for edge in path_edges:
                edge_source, edge_target = _edge_endpoints(edge)
                next_id = edge_target if edge_source == current else edge_source
                steps.append(
                    {
                        "from": id_to_node.get(current, {"id": current}),
                        "edge": edge,
                        "to": id_to_node.get(next_id or "", {"id": next_id}),
                        "confidence": edge_confidence(edge),
                    }
                )
                current = next_id or current
            return answer(True, steps)
        if len(path_edges) >= max_hops:
            continue
        for next_id, edge in adjacency.get(node_id, []):
            if next_id in seen:
                continue
            seen.add(next_id)
            queue.append((next_id, start_id, [*path_edges, edge]))
    return answer(False, [])


CALL_DIRECTIONS = ("callers", "callees")
CALLS_NOTE = (
    "Calls are read from the source, so dynamic calls (callbacks, decorators,"
    " reflection) can be missing."
)
INFERRED_NOTE = (
    "Inferred means MIMRY picked the target without an exact import to back it (a re-export,"
    " a method of an imported file, or a name match); check it before relying on it."
    " A name only link means the receiver's type is unknown, so only the name matched."
    " A route match pairs a request's URL with the one route that fits it."
)
# Past UNLINKED_LISTED, a name such as `get` gives only its count.
UNLINKED_LISTED = 20
UNLINKED_SHOWN = 5
# ponytail: substring match, not fuzzy; rank it if the hints miss.
_SIMILAR_LIMIT = 5


def calls_note(results: list[dict]) -> str:
    """CALLS_NOTE, plus INFERRED_NOTE if a shown result is inferred."""
    if any(r.get("confidence") == "INFERRED" for r in results):
        return f"{CALLS_NOTE} {INFERRED_NOTE}"
    return CALLS_NOTE


def unlinked_calls(graph: dict, name: str, path: str) -> dict | None:
    """Calls by ``name`` that MIMRY could not link to a definition, so
    they may reach the one in ``path``: {"name", "count", "calls"}, or
    None. Only calls in files of the same language count."""
    calls = [
        {"path": source, "line": line}
        for source, lines in (graph.get("unlinked_calls") or {}).get(name, {}).items()
        if call_family(source) == call_family(path) and not path_has_ignored_part(source)
        for line in lines
    ]
    if not calls:
        return None
    listed = calls if len(calls) <= UNLINKED_LISTED else []
    return {"name": name, "count": len(calls), "calls": listed}


def unlinked_text(unlinked: dict) -> str:
    count, name = unlinked["count"], unlinked["name"]
    calls, them = ("call", "it") if count == 1 else ("calls", "them")
    text = f'{count:,} other {calls} to "{name}" could not be linked to a definition'
    if not unlinked["calls"]:
        return f"{text}. Search for {them} before treating this as every caller."
    shown = [f"{c['path']}:{c['line']}" for c in unlinked["calls"][:UNLINKED_SHOWN]]
    rest = count - len(shown)
    return f"{text}: {', '.join(shown)}{f' and {rest} more' if rest else ''}"


def call_relations(graph: dict, target_ids: set[str], direction: str, depth: int) -> list[dict]:
    """Symbols that call the targets (``callers``) or that they call
    (``callees``), following ``calls`` edges breadth-first up to
    ``depth``.

    Returns ``{"node": node, "depth": hops, "confidence": c}`` for each
    symbol, at its shallowest depth. A symbol is reported once, and the
    targets are never reported, even when a cycle leads back to them.

    Confidence, per result:
    - Two edges joining the same pair count as one; EXTRACTED wins, the
      same rule as the dedup in core/build.py.
    - Depth 1 is the confidence of its edge.
    - Deeper, each layer is computed from the one before it: a node is
      EXTRACTED when some shortest path to it (of that many hops) uses
      only EXTRACTED edges, and INFERRED when every such path needs an
      inferred edge. Nodes and edges are visited in sorted order, so the
      answer does not depend on file or dict order.
    """
    if direction not in CALL_DIRECTIONS:
        raise ValueError(f"direction must be callers or callees, not {direction!r}")
    nodes = {str(n["id"]): n for n in graph.get("nodes") or [] if n.get("id") is not None}
    # Symbols of each name, for the same_name count of a by-name result.
    name_counts = Counter(_symbol_label(n) for n in nodes.values() if n.get("kind") in _CALLABLE)
    # adjacency[a][b]: (confidence, resolved_by) of the calls edge.
    adjacency: dict[str, dict[str, tuple[str, str | None]]] = defaultdict(dict)
    for edge in graph.get("links") or graph.get("edges") or []:
        source, target = _edge_endpoints(edge)
        if not source or not target or _edge_relation(edge) != "calls":
            continue
        step_from, step_to = (target, source) if direction == "callers" else (source, target)
        route = (edge_confidence(edge), edge.get("resolved_by"))
        known = adjacency[step_from].get(step_to)
        if known is None or _route_key(route) < _route_key(known):
            adjacency[step_from][step_to] = route
    seen = set(target_ids)
    frontier = {node_id: ("EXTRACTED", "type") for node_id in target_ids}
    found: list[dict] = []
    for hop in range(1, depth + 1):
        reached: dict[str, tuple[str, str | None]] = {}
        for node_id in sorted(frontier):
            for other, (edge_conf, edge_by) in adjacency.get(node_id, {}).items():
                if other in seen or other not in nodes:
                    continue
                conf, by = frontier[node_id]
                path = (
                    "EXTRACTED"
                    if conf == "EXTRACTED" and edge_conf == "EXTRACTED"
                    else "INFERRED",
                    _least_sure(by, edge_by),
                )
                if other not in reached or _route_key(path) < _route_key(reached[other]):
                    reached[other] = path
        if not reached:
            break
        seen.update(reached)
        frontier = reached
        for node_id, (conf, by) in sorted(reached.items()):
            node = nodes[node_id]
            hit = {"node": node, "depth": hop, "confidence": conf, "resolved_by": by}
            same = name_counts[_symbol_label(node)] - (node.get("kind") in _CALLABLE)
            if by == "name" and same:
                hit["same_name"] = same
            found.append(hit)
    return found


_CALLABLE = ("function", "method")


def _route_key(route: tuple[str, str | None]) -> tuple[int, int]:
    """Sort key of a route: EXTRACTED first, then the surest way."""
    confidence, by = route
    return (confidence != "EXTRACTED", BY_RANK.get(by, len(BY_RANK)))


def _least_sure(first: str | None, second: str | None) -> str | None:
    """The less sure of two ways: a path is as sure as its weakest. A
    graph from before MIMRY recorded the way has None."""
    return max(first, second, key=lambda by: BY_RANK.get(by, len(BY_RANK)))


def call_rows(hits: list[dict]) -> list[dict]:
    """``call_relations`` hits as the rows the callers answer prints."""
    return [
        {
            **_symbol_row(hit["node"]),
            "depth": hit["depth"],
            "confidence": hit["confidence"],
            "resolved_by": hit["resolved_by"],
            **({"same_name": hit["same_name"]} if "same_name" in hit else {}),
        }
        for hit in hits
    ]


def importing_files(graph: dict, target_files: set[str]) -> list[str]:
    """Files with an ``imports`` edge into one of ``target_files``.

    Only direct imports count, and the targets are left out.
    """
    nodes = {str(n["id"]): n for n in graph.get("nodes") or [] if n.get("id") is not None}
    found: set[str] = set()
    for edge in graph.get("links") or graph.get("edges") or []:
        source, target = _edge_endpoints(edge)
        if _edge_relation(edge) != "imports" or not source or not target:
            continue
        importer = node_source_file(nodes.get(source, {}))
        imported = node_source_file(nodes.get(target, {}))
        if importer and imported in target_files and importer not in target_files:
            found.add(importer)
    return sorted(found)


def referencing_files(
    graph: dict, target_files: set[str], target_symbol_ids: set[str]
) -> list[str]:
    """Files with a ``references`` edge onto the impact target.

    An edge counts when it ends on one of ``target_symbol_ids`` or on
    the file node of one of ``target_files``. An edge to another symbol
    of a target file (a table beside the view a query names) does not
    count. The targets are left out (#641).
    """
    nodes = {str(n["id"]): n for n in graph.get("nodes") or [] if n.get("id") is not None}
    found: set[str] = set()
    for edge in graph.get("links") or graph.get("edges") or []:
        source, target = _edge_endpoints(edge)
        if _edge_relation(edge) != "references" or not source or not target:
            continue
        target_node = nodes.get(target, {})
        on_file = (
            target_node.get("type") == "file" and node_source_file(target_node) in target_files
        )
        if not (target in target_symbol_ids or on_file):
            continue
        referencer = node_source_file(nodes.get(source, {}))
        if referencer and referencer not in target_files:
            found.add(referencer)
    return sorted(found)


def _symbol_label(node: dict) -> str:
    return str(node.get("label") or node.get("id"))


def _symbol_row(node: dict) -> dict:
    return {
        "name": _symbol_label(node),
        "kind": node.get("kind"),
        "path": node_source_file(node) or "",
        "line": node.get("line"),
    }


def empty_call_payload(name: str, relation: str, depth: int) -> dict:
    return {
        "name": name,
        "relation": relation,
        "depth": depth,
        "target": None,
        "results": [],
        "candidates": [],
        "ambiguous": False,
        "note": CALLS_NOTE,
    }


_FILE_LINE_RE = re.compile(r"^(?P<file>.+):(?P<line>\d+)$")


def split_file_line(file: str | None, line: int | None) -> tuple[str | None, int | None]:
    """A ``--file`` value may end in ``:N``, a line like ``--line N``.

    An explicit ``line`` wins over the one in ``file``.
    """
    match = _FILE_LINE_RE.match(file) if file else None
    if match is None:
        return file, line
    return match["file"], int(match["line"]) if line is None else line


def ambiguity_message(name: str, candidates: list[dict]) -> str:
    """The hint that picks one candidate: a file, else a line."""
    paths = [c["path"] for c in candidates]
    if len(set(paths)) == len(paths):
        hint = "add --file <path> to pick one"
    elif len(set(paths)) == 1:
        hint = "add --line N (or --file <path>:N) to pick one"
    else:
        hint = "add --file <path>, or --line N (or --file <path>:N) for one that shares its file"
    return f'Several symbols are named "{name}"; {hint}.'


def line_missed_message(name: str, file: str | None, line: int) -> str:
    where = f" in {file}" if file else ""
    return f'No symbol named "{name}" starts at or spans line {line}{where}.'


def _starts_or_spans(node: dict, line: int, span_ends: dict[tuple[str, int], int]) -> bool:
    """Whether ``line`` is where this symbol starts, or inside its span.

    The graph keeps only start lines, so ``span_ends`` supplies the last
    line of each symbol, keyed by (path, first line).
    """
    start = node.get("line")
    if start is None:
        return False
    if start == line:
        return True
    end = span_ends.get((node_source_file(node) or "", start), start)
    return start <= line <= end


def _definitions(nodes: list[dict]) -> list[list[dict]]:
    """Symbol nodes grouped into the definitions they stand for.

    A framework adapter adds its own symbol beside the parser's (a
    FastAPI endpoint is also a function), so one definition can have two
    nodes with the same name, file and line (#695). The parser's kind
    comes first in each group.
    """
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for node in nodes:
        groups[(_symbol_label(node), node_source_file(node), node.get("line"))].append(node)
    return [
        sorted(
            group, key=lambda n: (SYMBOL_KIND_PRIORITY.get(n.get("kind"), 99), str(n.get("id")))
        )
        for group in groups.values()
    ]


def call_lookup(
    graph: dict,
    name: str,
    relation: str,
    depth: int,
    file: str | None = None,
    line: int | None = None,
    span_ends: dict[tuple[str, int], int] | None = None,
) -> dict:
    """The answer to ``mimry callers`` / ``mimry callees`` for a name.

    ``name`` must resolve to exactly one symbol, narrowed by ``file``
    and, when several share it, by ``line``: the symbol that starts on
    that line, else the one whose span contains it. When several still
    match, ``ambiguous`` is set and ``candidates`` lists them. When
    ``line`` picks none, ``line_missed`` is set and ``candidates`` lists
    the symbols with that name. When none has the name, ``candidates``
    holds symbols whose name contains ``name``, ignoring case.
    """
    payload = empty_call_payload(name, relation, depth)
    wanted_file = file.replace("\\", "/") if file else None
    symbols = [n for n in graph.get("nodes") or [] if n.get("type") == "symbol"]

    def in_file(node: dict) -> bool:
        if wanted_file is None:
            return True
        src = node_source_file(node) or ""
        return src == wanted_file or src.endswith("/" + wanted_file)

    if wanted_file is not None:
        # Tells a missing function in that file from a missing file.
        payload["file_matched"] = any(in_file(n) for n in graph.get("nodes") or [])

    def by_location(row: dict) -> tuple:
        return (row["path"], row["line"] or 0, row["name"])

    def rows_of(matches: list[dict]) -> list[dict]:
        return sorted((_symbol_row(d[0]) for d in _definitions(matches)), key=by_location)

    targets = [n for n in symbols if _symbol_label(n) == name and in_file(n)]
    if line is not None and targets:
        at_line = [n for n in targets if _starts_or_spans(n, line, span_ends or {})]
        starts = [n for n in at_line if n.get("line") == line]
        # A symbol starting on the line beats one that only spans it.
        at_line = starts or at_line
        if not at_line:
            payload["line_missed"] = True
            payload["candidates"] = rows_of(targets)
            return payload
        targets = at_line
    definitions = _definitions(targets)
    if len(definitions) > 1:
        payload["ambiguous"] = True
        payload["candidates"] = rows_of(targets)
        return payload
    if not targets:
        needle = name.lower()
        similar = [n for n in symbols if needle in _symbol_label(n).lower()]
        payload["candidates"] = rows_of(similar)[:_SIMILAR_LIMIT]
        return payload

    target = definitions[0]
    payload["target"] = _symbol_row(target[0])
    hits = call_relations(graph, {str(n["id"]) for n in target}, relation, depth)
    rows = call_rows(hits)
    # Files with the most results first, then by path; inside a file by
    # depth, then line.
    per_file: dict[str, int] = defaultdict(int)
    for row in rows:
        per_file[row["path"]] += 1
    payload["results"] = sorted(
        rows,
        key=lambda r: (-per_file[r["path"]], r["path"], r["depth"], r["line"] or 0, r["name"]),
    )
    payload["note"] = calls_note(payload["results"])
    if relation == "callers":
        unlinked = unlinked_calls(graph, name, payload["target"]["path"])
        if unlinked:
            payload["unlinked"] = unlinked
    return payload


def _exact_surface_matches(nodes: list[dict], query: str) -> list[dict]:
    """Nodes whose id or label is ``query``, exact case first.

    A name that differs only in case (``run`` for the class ``Run``)
    ranks below one that matches exactly. Otherwise, the nodes defined
    in that file.
    """
    raw = query.strip().replace("\\", "/")
    wanted = raw.lower()
    ranked = []
    for node in nodes:
        label = str(node.get("label") or node.get("id"))
        node_id = str(node.get("id", ""))
        src = node_source_file(node) or ""
        if raw in (node_id, label):
            rank = 0
        elif wanted in (node_id.lower(), label.lower()):
            rank = 1
        elif wanted == src.lower():
            rank = 2
        else:
            continue
        ranked.append(
            (
                rank,
                label,
                {
                    "id": str(node.get("id")),
                    "label": label,
                    "path": src or "?",
                    "line": node.get("line"),
                    "score": 100 - rank,
                    "node": node,
                },
            )
        )
    best = min((rank for rank, _label, _match in ranked), default=None)
    return [
        match
        for rank, _label, match in sorted(ranked, key=lambda item: (item[0], item[1]))
        if rank == best
    ]


# How far a query's evidence travels along relationships, and how fast
# it decays. Two hops covers "the page calls a hook that calls the
# payments module" without letting a hub node drag in the whole
# repository.
_EXPANSION_DECAY = (0.35, 0.15)
# Verb per relation: (the file to the node, the node to the file).
_LINK_VERBS = {
    "imports": ("imports", "imported by"),
    "calls": ("calls", "called by"),
    "uses": ("uses", "used by"),
    "defines": ("defines", "defined by"),
    "contains": ("contains", "contained by"),
}


def _graph_link(
    node_by_id: dict[str, dict],
    relation_by_pair: dict[tuple[str, str], str],
    via_id: str,
    node_id: str,
) -> str:
    """How a reached node links to the node it was reached from (#647).

    Reads as the Why line does: ``imported by `hook.py``` when the via
    node imports this one, ``calls `find_rows``` when this one calls it.
    """
    label = str(node_by_id.get(via_id, {}).get("label") or via_id)
    if (via_id, node_id) in relation_by_pair:
        relation = relation_by_pair[(via_id, node_id)]
        verb = _LINK_VERBS.get(relation, (relation, relation + " from"))[1]
    else:
        relation = relation_by_pair.get((node_id, via_id), "relates")
        verb = _LINK_VERBS.get(relation, (relation, relation + " from"))[0]
    return f"{verb} `{label}`"


def _expand_along_edges(
    nodes: list[dict],
    links: list[dict],
    matched_scores: dict[str, int],
    by_file: dict[str, dict],
) -> None:
    """Carry query relevance from matched nodes to their neighbours.

    Scoring a node only on its own text is what a plain search index
    already does; it wins a multi-hop question only when the answer file
    happens to contain the query words. Following edges is the thing a
    graph is actually for.
    """
    if not matched_scores:
        return
    ends = [_edge_endpoints(edge) for edge in links]
    relation_by_pair: dict[tuple[str, str], str] = {}
    reached: dict[str, int] = {}
    # The node each reached node came from, for the Why line (#647).
    reached_from: dict[str, str] = {}
    frontier = dict(matched_scores)
    for decay in _EXPANSION_DECAY:
        # Only the edges at the frontier, a small part of a large graph.
        adjacency: dict[str, set[str]] = defaultdict(set)
        for (source, target), edge in zip(ends, links, strict=True):
            if (source in frontier or target in frontier) and source and target:
                adjacency[source].add(target)
                adjacency[target].add(source)
                relation_by_pair.setdefault((source, target), _edge_relation(edge))
        nxt: dict[str, int] = {}
        for node_id in sorted(frontier):
            carried = int(frontier[node_id] * decay)
            if carried <= 0:
                continue
            for neighbour in sorted(adjacency.get(node_id, ())):
                # Directly matched nodes keep their own score. Letting
                # expansion top them up as well was measured and scored
                # worse overall (ndcg 0.6845 vs 0.6907): it rewards
                # whichever file has the most neighbours rather than the
                # one the query is actually about.
                if neighbour in matched_scores:
                    continue
                if carried > reached.get(neighbour, 0):
                    reached[neighbour] = carried
                    reached_from[neighbour] = node_id
                    nxt[neighbour] = carried
        frontier = nxt
        if not frontier:
            break
    if not reached:
        return

    node_by_id = {str(n.get("id")): n for n in nodes if n.get("id")}
    # One contribution per file, from its most strongly reached node.
    # Summing every reached node let large hub files, which neighbour
    # everything, top queries they have nothing specific to do with.
    best_reached: dict[str, int] = {}
    # The strongest reached node linked from another file (#647).
    # A file reached only from its own symbols has no such link.
    best_link: dict[str, tuple[int, str, str]] = {}
    for node_id in sorted(reached):
        node = node_by_id.get(node_id)
        src = node_source_file(node) if node else None
        if src and reached[node_id] > best_reached.get(src, 0):
            best_reached[src] = reached[node_id]
        via_node = node_by_id.get(reached_from[node_id])
        via_src = node_source_file(via_node) if via_node else None
        # A test file is not a result the task connects to (#647).
        if src and via_src and via_src != src and not is_test_file(via_src):
            if reached[node_id] > best_link.get(src, (0, "", ""))[0]:
                best_link[src] = (reached[node_id], reached_from[node_id], node_id)

    for src, carried in sorted(best_reached.items()):
        row = by_file.setdefault(
            src, {"path": src, "score": 0, "reasons": set(), "nodes": [], "parts": {}}
        )
        row["score"] += carried
        row["parts"]["graph_reached"] = carried
        row["reasons"].add("reached by MIMRY graph relationship")
        if src in best_link:
            # Named in the Why line, not in the reason string (#647).
            _, via_id, node_id = best_link[src]
            row["graph_link"] = _graph_link(node_by_id, relation_by_pair, via_id, node_id)


_LABEL_WEIGHT = 30
_PATH_WEIGHT = 25
_COVERAGE_WEIGHT = 12


def _term_weights(
    terms: list[str], total_files: int, file_hits: dict[str, tuple]
) -> dict[str, float]:
    """Inverse document frequency over files: a rare query word is
    stronger evidence.

    "fish" in a task about fish shell completion points at one file;
    "completion" points at a dozen. Treating them equally ranked
    whichever file matched the common word most often.
    """
    df = dict.fromkeys(terms, 0)
    for path_hits, node_hits in file_hits.values():
        for term in path_hits.union(*(hits for hits, _ in node_hits)):
            df[term] += 1
    return {term: 1.0 + math.log((total_files + 1) / (df[term] + 1)) for term in terms}


def graph_rows(
    root: Path,
    query: str,
    limit: int | None = 10,
    minified_paths: frozenset[str] = frozenset(),
    graph: dict | None = None,
) -> list[dict]:
    # A caller that already loaded the graph passes it, so the file is
    # parsed once per search rather than once per check.
    g = load_graph(root) if graph is None else graph
    nodes = g.get("nodes") or []
    links = g.get("links") or g.get("edges") or []
    terms = query_terms(query)

    if not terms:
        return []
    intent = intent_terms(query)

    by_file: dict[str, dict] = {}
    degree = Counter(str(e["source"]) for e in links if e.get("source"))
    degree.update(str(e["target"]) for e in links if e.get("target"))

    located = location_terms(terms)
    nodes_by_file: dict[str, list[dict]] = defaultdict(list)
    for n in nodes:
        src = node_source_file(n)
        if src:
            nodes_by_file[src].append(n)
    path_tokens = {src: text_terms(src) for src in nodes_by_file}
    # Splitting every label is the slow part on a large graph. Tokens
    # that match share their first three letters (term_matches_token),
    # so a label without such a start has nothing to match.
    may_match = re.compile("|".join(re.escape(t[:3] if len(t) > 3 else t) for t in located))
    label_tokens = {
        id(n): text_terms(text) if may_match.search(text.lower()) else frozenset()
        for file_nodes in nodes_by_file.values()
        for n in file_nodes
        for text in (f"{n.get('label', '')} {n.get('norm_label', '')}",)
    }
    matches = matching_tokens(located, set().union(*path_tokens.values(), *label_tokens.values()))

    matched_tokens = frozenset().union(*matches.values())

    def hits_in(tokens: frozenset[str]) -> frozenset[str]:
        if tokens.isdisjoint(matched_tokens):
            return frozenset()
        return frozenset(term for term in located if not tokens.isdisjoint(matches[term]))

    file_hits: dict[str, tuple[frozenset[str], list[tuple[frozenset[str], dict]]]] = {}
    for src, file_nodes in sorted(nodes_by_file.items()):
        node_hits = [(hits, n) for n in file_nodes if (hits := hits_in(label_tokens[id(n)]))]
        path_hits = hits_in(path_tokens[src])
        if node_hits or path_hits:
            file_hits[src] = (path_hits, node_hits)
    weights = _term_weights(located, len(nodes_by_file), file_hits)

    matched_scores: dict[str, int] = {}
    for src, (path_hits, node_hits) in file_hits.items():
        matched = sorted(
            ((sum(weights[t] for t in hits), hits, n) for hits, n in node_hits),
            key=lambda item: (-item[0], str(item[2].get("id"))),
        )
        # A file is as relevant as its best match, not the sum of all of
        # them. Summing let test files, with dozens of descriptively
        # named cases, outrank the one source file the task is about.
        best_weight, best_hits, best = matched[0] if matched else (0.0, frozenset(), None)
        covered = best_hits.union(*(hits for _, hits, _ in matched))
        path_weight = sum(weights[t] for t in path_hits)
        coverage_weight = sum(weights[t] for t in covered - best_hits)
        multi_weight = min(15.0, 5 * math.log2(len(matched))) if len(matched) > 1 else 0.0
        score = (
            _LABEL_WEIGHT * best_weight
            + _PATH_WEIGHT * path_weight
            + _COVERAGE_WEIGHT * coverage_weight
            + multi_weight
        )
        # Raw signal values behind score, before the weights, for a
        # later fit of those weights.
        parts = {
            "graph_label": best_weight,
            "graph_path": path_weight,
            "graph_coverage": coverage_weight,
            "graph_matches": len(matched),
            "graph_multi": multi_weight,
        }
        reasons = set()
        if matched:
            reasons.add("graph node label match")
        if path_hits:
            reasons.add("graph source file match")
        if best is not None:
            # Topology of the best match only, for the same reason as
            # above.
            deg = degree.get(str(best.get("id")), 0)
            in_community = best.get("community") is not None
            topology_boost = min(25, deg * 5) + (5 if in_community else 0)
            parts["graph_degree"] = deg
            parts["graph_topology"] = topology_boost
            if topology_boost:
                score += topology_boost
                detail = ", ".join(
                    filter(
                        None,
                        (f"degree {deg}" if deg else "", "in a community" if in_community else ""),
                    )
                )
                reasons.add(f"graph topology boost {topology_boost} ({detail})")
        by_file[src] = {
            "path": src,
            "score": int(round(score)),
            "reasons": reasons,
            "nodes": [str(n.get("label") or n.get("id")) for _, _, n in matched],
            "parts": parts,
        }
        for node_weight, _, n in matched:
            node_id = str(n.get("id"))
            matched_scores[node_id] = max(
                matched_scores.get(node_id, 0), int(round(_LABEL_WEIGHT * node_weight))
            )

    _expand_along_edges(nodes, links, matched_scores, by_file)

    rows = []
    for row in by_file.values():
        before_intent = row["score"]
        row["parts"]["graph_score"] = before_intent
        row["score"], intent_reasons = apply_intent_adjustment(
            row["score"],
            row["path"],
            intent,
            graph=True,
            minified=row["path"] in minified_paths,
        )
        row["parts"]["intent_multiplier"] = (
            round(row["score"] / before_intent, 4) if before_intent else 1.0
        )

        if row["score"] <= 0:
            continue
        row["reasons"].update(intent_reasons)
        node_preview = ", ".join(row["nodes"][:4])
        reason = ", ".join(sorted(row["reasons"]))
        if node_preview:
            reason += f"; nodes: {node_preview}"
        rows.append(
            {
                "path": row["path"],
                "score": row["score"],
                "reason": reason,
                "source": "graph",
                "parts": row["parts"],
                "graph_link": row.get("graph_link", ""),
            }
        )
    return sorted(rows, key=lambda r: (-r["score"], r["path"]))[:limit]


def relationship_edges(root: Path, selected_paths: list[str], max_edges: int = 12) -> list[dict]:
    """Graph edges touching ``selected_paths``, in graph order."""
    g = load_graph(root)
    nodes = g.get("nodes") or []
    links = g.get("links") or g.get("edges") or []
    id_to_node = {str(n.get("id")): n for n in nodes if n.get("id")}
    selected = set(selected_paths)
    edges = []
    for e in links:
        s = id_to_node.get(str(e.get("source")))
        t = id_to_node.get(str(e.get("target")))
        if not s or not t:
            continue
        sf = node_source_file(s)
        tf = node_source_file(t)
        if sf not in selected and tf not in selected:
            continue
        edges.append(_edge_record(e, s, t, sf, tf))
        if len(edges) >= max_edges:
            break
    return edges


def _edge_record(e: dict, s: dict, t: dict, sf: str | None, tf: str | None) -> dict:
    return {
        "source": str(s.get("label") or s.get("id")),
        "relation": str(e.get("relation") or e.get("type") or "relates"),
        "target": str(t.get("label") or t.get("id")),
        "source_file": sf or "?",
        "target_file": tf or "?",
        "confidence": str(e.get("confidence") or e.get("confidence_score") or ""),
    }


def connection_edges(
    root: Path, top_paths: list[str], key_symbols: set[tuple[str, str]], max_edges: int = 6
) -> list[dict]:
    """Graph edges that link the task's top files and key symbols.

    An endpoint counts when it is one of ``top_paths`` (a file), or one
    of ``key_symbols`` (name, path). Edges between two different top
    files come first, then the rest in graph order. A ``defines`` edge
    comes last, since the key symbols table already shows where each
    symbol lives.
    """
    g = load_graph(root)
    nodes = g.get("nodes") or []
    links = g.get("links") or g.get("edges") or []
    id_to_node = {str(n.get("id")): n for n in nodes if n.get("id")}
    top = set(top_paths)

    def admitted(node: dict) -> bool:
        if node.get("type") == "symbol":
            name = str(node.get("label") or node.get("id"))
            return (name, node_source_file(node)) in key_symbols
        return node_source_file(node) in top

    ranked = []
    for e in links:
        s = id_to_node.get(str(e.get("source")))
        t = id_to_node.get(str(e.get("target")))
        if not s or not t or not admitted(s) or not admitted(t):
            continue
        sf = node_source_file(s)
        tf = node_source_file(t)
        cross_top = sf in top and tf in top and sf != tf
        defines = _edge_relation(e) == "defines"
        ranked.append(((not cross_top, defines), _edge_record(e, s, t, sf, tf)))
    ranked.sort(key=lambda item: item[0])
    return [row for _, row in ranked[:max_edges]]


def relationship_lines(root: Path, selected_paths: list[str], max_lines: int = 12) -> list[str]:
    lines = []
    for e in relationship_edges(root, selected_paths, max_lines):
        line = (
            f"- `{markdown_inline(e['source'])}` --{markdown_inline(e['relation'])}-->"
            f" `{markdown_inline(e['target'])}` ({markdown_inline(e['source_file'])} ->"
            f" {markdown_inline(e['target_file'])})"
        )
        if e["confidence"]:
            line += f" [{markdown_inline(e['confidence'])}]"
        lines.append(line)
    return lines
