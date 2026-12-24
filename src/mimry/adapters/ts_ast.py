from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from ..constants import EXPORT_RE, IMPORT_RE, REQUIRE_RE
from ..core.languages import (
    GRAMMAR_UNAVAILABLE,
    GrammarUnavailableError,
    js_declarator_kind,
    load_parser,
)
from ..paths import stable_id
from ..security import is_text

TS_EXTENSIONS = {".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"}


def _language_for(extension: str) -> str:
    if extension == ".tsx":
        return "tsx"
    if extension == ".jsx":
        return "javascript"
    if extension in (".ts", ".mts", ".cts"):
        return "typescript"
    return "javascript"


def _text(source: bytes, node: Any) -> str:
    # UTF-8 bytes, not str: tree-sitter offsets are byte offsets. See
    # core/languages.py::_text.
    return source[node.start_byte() : node.end_byte()].decode("utf-8", "replace")


def _line(node: Any) -> int | None:
    try:
        return int(node.start_position().row) + 1
    except Exception:
        return None


def _end_line(node: Any) -> int | None:
    try:
        return int(node.end_position().row) + 1
    except Exception:
        return None


def _children(node: Any):
    for i in range(node.child_count()):
        yield node.child(i)


def _walk(node: Any):
    """Depth-first walk of tree, document order.

    Iterative: a recursive generator hands every node up through one
    frame per tree level, which made walking deep parse trees quadratic
    in their depth.
    """
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        count = current.child_count()
        if count:
            stack.extend([current.child(i) for i in range(count - 1, -1, -1)])


def _first_identifier(node: Any, source: str) -> str | None:
    if node.kind() in {"identifier", "property_identifier", "type_identifier"}:
        return _text(source, node)
    for child in _children(node):
        found = _first_identifier(child, source)
        if found:
            return found
    return None


def _parent_kinds(node: Any, limit: int = 3) -> set[str]:
    kinds: set[str] = set()
    cur = node.parent()
    for _ in range(limit):
        if cur is None:
            break
        kinds.add(cur.kind())
        cur = cur.parent()
    return kinds


def _fallback_imports_exports(source: str) -> tuple[list[str], list[str]]:
    imports = [a or b for a, b in IMPORT_RE.findall(source) if a or b]
    imports += [m for m in REQUIRE_RE.findall(source) if m]
    exports = [m for m in EXPORT_RE.findall(source) if m]
    return sorted(set(imports)), sorted(set(exports))


def _fallback_symbols_regex(
    source: str, file_record: dict[str, Any], path: Path, extension: str | None = None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract symbols using regex when tree-sitter fails.

    Recovers top-level function, class, async function, export default
    function, and arrow function declarations. Uses tree-sitter kinds to
    match the parsed path.
    """
    symbols: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []
    seen: set[tuple[str, str, int]] = set()
    # Match tree-sitter path which stores the raw suffix lowercased
    ext = extension if extension is not None else path.suffix.lower()
    lang = ext.lstrip(".")

    patterns = [
        (r"^export\s+default\s+(?:async\s+)?function\s+([A-Za-z_$][\w$]*)", "function"),
        (r"^(?:export\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)", "function"),
        (r"^(?:export\s+)?class\s+([A-Za-z_$][\w$]*)", "class"),
        (
            r"^(?:export\s+)?const\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s+)?\([^)]*\)\s*=>",
            "function",
        ),
    ]

    for line_num, line in enumerate(source.splitlines(), 1):
        for pattern, kind in patterns:
            match = re.match(pattern, line)
            if match:
                name = match.group(1)
                exported = line.startswith("export")
                key = (name, kind, line_num)
                if key not in seen:
                    seen.add(key)
                    sid = stable_id(file_record["file_id"], name, kind, line_num)
                    symbols.append(
                        {
                            "symbol_id": sid,
                            "file_id": file_record["file_id"],
                            "name": name,
                            "kind": kind,
                            "language": lang,
                            "exported": exported,
                            "line_start": line_num,
                            "line_end": line_num,
                        }
                    )
                    edges.append(
                        {
                            "edge_id": stable_id(file_record["file_id"], sid, "defines"),
                            "source_type": "file",
                            "source_id": file_record["file_id"],
                            "target_type": "symbol",
                            "target_id": sid,
                            "edge_type": "defines",
                            "confidence": 0.75,
                        }
                    )
                break

    return symbols, edges


def parse_ts_like(
    path: Path,
    root: Path,
    file_record: dict[str, Any],
    source: str | None = None,
    extension: str | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str], list[str], str, str]:
    """Parse JS/TS/JSX/TSX with tree-sitter and return
    symbols/edges/imports/exports/status/adapter_name.

    Pass `source` (decoded text) to avoid reopening the file during
    indexing. If source is None, will read from path (for non-indexing
    use). `extension` (lowercased, with the dot) picks the grammar in
    place of the path's own suffix.
    """
    if not is_text(path):
        return [], [], [], [], "parse_error:non_text", "typescript-ast"
    if source is None:
        source = path.read_text(encoding="utf-8", errors="ignore")
    ext = extension if extension is not None else path.suffix.lower()
    imports, exports = _fallback_imports_exports(source)
    symbols: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []
    seen: set[tuple[str, str, int | None]] = set()

    try:
        parser = load_parser(_language_for(ext))
        tree = parser.parse(source)
        root_node = tree.root_node()
    except GrammarUnavailableError:
        fallback_symbols, fallback_edges = _fallback_symbols_regex(
            source, file_record, path, extension=ext
        )
        return (
            fallback_symbols,
            fallback_edges,
            imports,
            exports,
            GRAMMAR_UNAVAILABLE,
            "js-ts-regex",
        )
    except Exception:
        fallback_symbols, fallback_edges = _fallback_symbols_regex(
            source, file_record, path, extension=ext
        )
        return fallback_symbols, fallback_edges, imports, exports, "ok", "js-ts-regex"

    # The regex fallback above needed str; everything below indexes by
    # byte offset.
    source = source.encode("utf-8")

    language = ext.lstrip(".")

    def add_symbol(
        name: str | None, kind: str, node: Any, exported: bool = False, confidence: float = 0.95
    ) -> None:
        if not name:
            return
        key = (name, kind, _line(node))
        if key in seen:
            return
        seen.add(key)
        sid = stable_id(file_record["file_id"], name, kind, _line(node) or 0)
        symbols.append(
            {
                "symbol_id": sid,
                "file_id": file_record["file_id"],
                "name": name,
                "kind": kind,
                "language": language,
                "exported": exported,
                "line_start": _line(node),
                "line_end": _end_line(node),
            }
        )
        edges.append(
            {
                "edge_id": stable_id(file_record["file_id"], sid, "defines"),
                "source_type": "file",
                "source_id": file_record["file_id"],
                "target_type": "symbol",
                "target_id": sid,
                "edge_type": "defines",
                "confidence": confidence,
            }
        )

    for node in _walk(root_node):
        kind = node.kind()
        parents = _parent_kinds(node)
        exported = "export_statement" in parents
        if kind == "function_declaration":
            add_symbol(_first_identifier(node, source), "function", node, exported)
        elif kind in ("class_declaration", "abstract_class_declaration"):
            add_symbol(_first_identifier(node, source), "class", node, exported)
        elif kind == "interface_declaration":
            # A receiver's declared type, read by the call resolver.
            add_symbol(_first_identifier(node, source), "interface", node, exported)
        elif kind == "method_definition":
            # A method is the real call unit in OO JS/TS. Without it,
            # calls inside a method attribute to the enclosing class and
            # method calls have no target.
            add_symbol(_first_identifier(node, source), "method", node)
        elif kind == "variable_declarator":
            # `const { a, b } = obj` declares no single name.
            target = node.child_by_field_name("name")
            if target is None or target.kind() != "identifier":
                continue
            name = _text(source, target)
            value = node.child_by_field_name("value")
            symbol_kind = js_declarator_kind(
                value, source, lambda n: n.kind(), _children, _text, _walk
            )
            add_symbol(name, symbol_kind, node, exported, 0.85)
        elif kind in {"jsx_opening_element", "jsx_self_closing_element"}:
            name = _first_identifier(node, source)
            add_symbol(name, "jsx_element", node, False, 0.75)

    if root_node.has_error():
        return (
            symbols,
            edges,
            imports,
            exports,
            "parse_error:tree_sitter_has_error",
            "typescript-ast",
        )
    return symbols, edges, imports, exports, "ok", "typescript-ast"
