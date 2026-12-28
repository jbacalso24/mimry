"""Python text for a Jupyter notebook, on the notebook's line numbers.

The text has exactly as many lines as the ``.ipynb`` file, so every
line number the index keeps is a line of the notebook. Outputs,
metadata and raw cells never reach the text.
"""

from __future__ import annotations

import ast
import json
import re

_CELL_TYPES = frozenset(("code", "markdown", "raw"))
_SOURCE_KEY = '"source":'
# IPython lines that are not Python: %magic, !shell, ?name, name? and
# files = !ls. A comment that ends in ? is not one of them.
_IPYTHON_LINE = re.compile(
    r"\s*(?:[%!]|\?{1,2}\w|[\w.]+(?:\s*,\s*[\w.]+)*\s*=\s*[%!]|[\w.*]+\?{1,2}\s*$)"
)


def notebook_source(data: bytes) -> bytes | None:
    """Python text for a notebook's bytes, or None when it is unsafe.

    None covers invalid JSON, a notebook that is not nbformat 4, a
    kernel that is not Python, a source that is one string, and any
    source line that does not sit on a line of its own in the file.
    """
    try:
        text = data.decode("utf-8-sig")
        notebook = json.loads(text)
    except (ValueError, RecursionError):
        return None
    cells = _python_cells(notebook)
    if cells is None:
        return None
    lines = [line.rstrip("\r") for line in text.split("\n")]
    # Jupyter writes each "source" key on a line of its own, so the key
    # lines are found by line. One per cell, or the mapping is unsafe.
    anchors = [i for i, line in enumerate(lines) if line.lstrip().startswith(_SOURCE_KEY)]
    if len(anchors) != len(cells):
        return None
    out = [""] * len(lines)
    for cell, start in zip(cells, anchors, strict=True):
        texts = _element_lines(lines, start, cell["source"])
        if texts is None:
            return None
        if cell["cell_type"] == "markdown":
            for offset, line in enumerate(texts, 1):
                out[start + offset] = f"# {line}" if line.strip() else ""
        elif cell["cell_type"] == "code":
            # A cell whose first code line is a cell magic is blanked.
            first = next((line.lstrip() for line in texts if line.strip()), "")
            for offset, line in enumerate(texts, 1):
                out[start + offset] = "" if first.startswith("%%") else _code_line(line)
    _keep_parsing_cells(out, anchors)
    try:
        return "\n".join(out).encode("utf-8")
    except UnicodeEncodeError:
        return None


def _python_cells(notebook: object) -> list[dict] | None:
    """The notebook's cells, when they are Python nbformat 4 cells."""
    if not isinstance(notebook, dict) or notebook.get("nbformat") != 4:
        return None
    cells = notebook.get("cells")
    metadata = notebook.get("metadata", {})
    if not isinstance(cells, list) or not isinstance(metadata, dict):
        return None
    for key, field in (("kernelspec", "language"), ("language_info", "name")):
        info = metadata.get(key, {})
        if not isinstance(info, dict):
            return None
        language = info.get(field)
        if language is not None and (
            not isinstance(language, str) or language.lower() != "python"
        ):
            return None
    for cell in cells:
        if (
            not isinstance(cell, dict)
            or cell.get("cell_type") not in _CELL_TYPES
            or not isinstance(cell.get("source"), list)
        ):
            return None
    return cells


def _element_lines(lines: list[str], start: int, source: list) -> list[str] | None:
    """The source elements, each verified to sit on its own line.

    Each element is compared with its decoded line, so a line that is
    not the element the JSON parser found makes the notebook unsafe.
    """
    head = lines[start].strip().rstrip(",")
    if head != (_SOURCE_KEY + " []" if not source else _SOURCE_KEY + " ["):
        return None
    texts = []
    for offset, element in enumerate(source, 1):
        if start + offset >= len(lines) or not isinstance(element, str):
            return None
        try:
            decoded = json.loads(lines[start + offset].strip().rstrip(","))
        except ValueError:
            return None
        if decoded != element:
            return None
        # The trailing newline is the line break itself.
        text = element[:-1] if element.endswith("\n") else element
        text = text[:-1] if text.endswith("\r") else text
        if "\n" in text or "\r" in text:
            return None
        texts.append(text)
    closing = start + len(source) + 1
    if source and (closing >= len(lines) or lines[closing].strip() not in ("]", "],")):
        return None
    return texts


def _code_line(text: str) -> str:
    """A code line, with IPython shell, magic and help lines blanked.

    A blanked line keeps ``pass`` at its indent, so a block body stays
    valid.
    """
    if _IPYTHON_LINE.match(text) is None:
        return text
    indent = text[: len(text) - len(text.lstrip())]
    return f"{indent}pass" if indent else ""


def _parses(text: str) -> bool:
    try:
        ast.parse(text)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return False
    return True


def _keep_parsing_cells(out: list[str], anchors: list[int]) -> None:
    """Blank each cell that does not parse alone, keep the others.

    Each cell is parsed once. The whole text is parsed again only after
    a cell was blanked, so the cost stays linear in the file size.
    """
    if _parses("\n".join(out)):
        return
    bounds = [*anchors[1:], len(out)]
    for start, end in zip(anchors, bounds, strict=True):
        if not _parses("\n".join(out[start:end])):
            out[start:end] = [""] * (end - start)
