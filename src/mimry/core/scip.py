"""Reads a SCIP index: the definitions and references a compiler wrote.

A repository may hold an `index.scip` at its root, made by a tool such
as scip-python or scip-typescript. MIMRY never makes one. It is read as
untrusted input: only its positions and symbol names are used, to pick
between symbols MIMRY already has, and nothing from it is stored.

The file is a protobuf message. Only the few fields needed are decoded:

    Index.documents = 2
    Document.relative_path = 1, .occurrences = 2
    Occurrence.range = 1, .symbol = 2, .symbol_roles = 3
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Iterator
from pathlib import Path

from ..constants import SCIP_FILE

_DEFINITION = 1  # the bit of symbol_roles
# The last name of a symbol: `pkg/mod.py/Repo#find().` names find.
_LAST_NAME = re.compile(r"(?:`((?:[^`]|``)+)`|([\w$+-]+))(?:\([\w$+-]*\))?[#.!]$")


class ScipError(ValueError):
    """The bytes are not a SCIP index."""


def scip_file(root: str | Path) -> Path | None:
    """The SCIP index at the repository root, if there is one."""
    path = Path(root) / SCIP_FILE
    return path if path.is_file() and not path.is_symlink() else None


def scip_identity(root: str | Path) -> str | None:
    """Changes whenever the SCIP index does. None without one."""
    path = scip_file(root)
    if path is None:
        return None
    info = path.stat()
    return f"{info.st_mtime_ns}:{info.st_size}"


def _varint(data: bytes, pos: int, end: int) -> tuple[int, int]:
    value = shift = 0
    while pos < end and shift < 64:
        byte = data[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if byte < 0x80:
            return value, pos
        shift += 7
    raise ScipError("a number is cut off")


def _fields(data: bytes, pos: int, end: int) -> Iterator[tuple[int, int, int]]:
    """(field number, start, end) of each length-delimited field, and
    (field number, value, -1) of each number."""
    while pos < end:
        tag, pos = _varint(data, pos, end)
        kind = tag & 7
        if kind == 0:
            value, pos = _varint(data, pos, end)
            yield tag >> 3, value, -1
            continue
        if kind == 2:
            size, pos = _varint(data, pos, end)
        elif kind in (1, 5):
            size = 8 if kind == 1 else 4
        else:
            raise ScipError(f"unknown field type {kind}")
        if size > end - pos:
            raise ScipError("a field is cut off")
        if kind == 2:
            yield tag >> 3, pos, pos + size
        pos += size


def _occurrences(data: bytes, start: int, end: int) -> Iterator[tuple[str, int, bool]]:
    """(symbol, 1-based line, is a definition) in one document."""
    for number, at, stop in _fields(data, start, end):
        if number != 2 or stop < 0:
            continue
        line, symbol, roles = None, "", 0
        for field, value, until in _fields(data, at, stop):
            if field == 1 and line is None:
                # Packed, or one number at a time; the line comes first.
                line = value if until < 0 else _varint(data, value, until)[0]
            elif field == 2 and until >= 0:
                symbol = data[value:until].decode("utf-8", "replace")
            elif field == 3 and until < 0:
                roles = value
        if line is not None and symbol and not symbol.startswith("local "):
            yield symbol, line + 1, bool(roles & _DEFINITION)


class ScipIndex:
    """Answers what a call refers to, from an index's bytes.

    ``fresh`` holds the files that have not changed since the index was
    made; what it says about any other file is left out.
    """

    def __init__(self, data: bytes, symbols_by_file: dict[str, list[dict]], fresh: set[str]):
        self._symbols = symbols_by_file
        self._defined: dict[str, tuple[str, int] | None] = {}
        self._used: dict[tuple[str, int], set[str]] = {}
        self._names: dict[str, str | None] = {}
        for number, start, end in _fields(data, 0, len(data)):
            if number != 2 or end < 0:
                continue
            path = next(
                (
                    data[at:stop].decode("utf-8", "replace")
                    for field, at, stop in _fields(data, start, end)
                    if field == 1 and stop >= 0
                ),
                "",
            )
            path = posixpath.normpath(path.replace("\\", "/"))
            for symbol, line, is_definition in _occurrences(data, start, end):
                if is_definition:
                    self._defined.setdefault(symbol, (path, line) if path in fresh else None)
                elif path in fresh:
                    self._used.setdefault((path, line), set()).add(symbol)

    def _name(self, symbol: str) -> str | None:
        if symbol not in self._names:
            match = _LAST_NAME.search(symbol)
            self._names[symbol] = (match[1] or match[2]) if match else None
        return self._names[symbol]

    def targets(self, path: str, line: int | None, name: str) -> list[dict] | None:
        """The symbols that a call of ``name`` on this line refers to.

        None when the index does not say. An empty list when what it
        names is defined outside the repository.
        """
        used = [s for s in self._used.get((path, line), ()) if self._name(s) == name]
        if not used:
            return None
        found = []
        for symbol in sorted(used):
            if symbol not in self._defined:
                continue
            where = self._defined[symbol]
            if where is None:
                return None  # defined in a file that has changed since
            around = [
                s
                for s in self._symbols.get(where[0], ())
                if s.get("name") == name
                and (s.get("line_start") or 0) <= where[1] <= (s.get("line_end") or where[1])
            ]
            if not around:
                return None  # defined here, but MIMRY has no symbol for it
            symbol_here = max(around, key=lambda s: s.get("line_start") or 0)
            found.append(
                {
                    "file": where[0],
                    "symbol": name,
                    "symbol_id": symbol_here.get("symbol_id"),
                    "confidence": "EXTRACTED",
                    "by": "scip",
                }
            )
        return found
