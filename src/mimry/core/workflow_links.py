"""Scripts a GitHub Actions workflow calls from its `run:` steps (#690).

Each step's `run` text is parsed with the Bash grammar. A script the
step runs becomes an import of the workflow file, so `mimry impact` on
the script lists the workflow. Paths are relative to the folder that
holds `.github`, which is where the resolver looks.
"""

from __future__ import annotations

import posixpath
import re

from .data_files import _yaml_mapping, _yaml_pair
from .languages import GrammarUnavailableError, load_language

# A `${{ ... }}` action becomes `$xxx` of the same length, so a word
# holding one is never read as a literal path and offsets still hold.
_ACTION = re.compile(rb"\$\{\{.*?\}\}", re.S)
_UNREADABLE = re.compile(r"[$*?\[`{]")
_SHELLS = frozenset(("bash", "sh"))
_RUNNERS = frozenset(("uv", "deno", "bun"))
_INTERPRETER = re.compile(r"python[\d.]*|bash|sh|zsh|node|ruby|perl|php|pwsh|Rscript|tsx|ts-node")
# Options that give inline code, so the command names no script. To a
# shell only -c does; `bash -e x.sh` runs the script.
_INLINE = frozenset(("-c", "-e", "-r", "-p", "-Command"))
# Commands that only print the words after them.
_PRINTERS = frozenset(("echo", "printf"))
_FLOW_SCALARS = frozenset(("plain_scalar", "double_quote_scalar", "single_quote_scalar"))
# A word after an interpreter counts as its script only when it looks
# like one, so `pacman ... python python-build` links nothing.
_SCRIPT_FILE = re.compile(r"/|\.(?:py|sh|bash|zsh|js|mjs|cjs|ts|tsx|rb|pl|php|ps1|R)$")


def workflow_imports(root, raw: bytes) -> list[dict]:
    """``{"module", "line"}`` for each script the workflow's steps call.

    ``root`` is the parsed tree, ``raw`` the source it was parsed from.
    A workflow with a syntax error yields no links.
    """
    if root.has_error:
        return []
    try:
        from tree_sitter import Parser

        parser = Parser(load_language("bash"))
    except GrammarUnavailableError:
        return []
    links: dict[str, int] = {}
    documents = root.children if root.type == "stream" else [root]
    for document in documents:
        top = _yaml_mapping(document)
        if top is None:
            continue
        top_run = _run_defaults(raw, top)
        jobs = _child_mapping(raw, top, "jobs")
        if jobs is None:
            continue
        for pair in jobs.children:
            if pair.type != "block_mapping_pair":
                continue
            job = _mapping_of(pair.child_by_field_name("value"))
            job_run = _run_defaults(raw, job)
            for step in _steps(raw, job):
                _step_links(raw, parser, step, job_run, top_run, links)
    return [{"module": path, "line": line} for path, line in links.items()]


def _step_links(raw, parser, step, job_run, top_run, links) -> None:
    """Add the scripts one `run` step calls to ``links``."""
    found, shell = _setting(raw, "shell", (step, job_run, top_run))
    if not found:
        shell = "bash"
    if shell is None or not shell.split():
        return
    if shell.split()[0].rsplit("/", 1)[-1] not in _SHELLS:
        return
    found, directory = _setting(raw, "working-directory", (step, job_run, top_run))
    cwd = ""
    if found:
        cwd = None if directory is None or "$" in directory else _join("", directory)
    run = _pair(raw, step, "run")
    pieces = None if run is None else _pieces(raw, run)
    if not pieces:
        return
    text = b"".join(piece for piece, _ in pieces)
    linemap = [line for piece, line in pieces for _ in piece]
    text = _ACTION.sub(lambda match: b"$" + b"x" * (len(match.group()) - 1), text)
    tree = parser.parse(text).root_node
    for command in _commands(tree):
        name = _word(_text(text, command.child_by_field_name("name")))
        argv = [_word(_text(text, arg)) for arg in command.children_by_field_name("argument")]
        if name is None:
            continue
        if name == "cd":
            target = argv[0] if len(argv) == 1 else None
            cwd = None if cwd is None or target is None or target == "-" else _join(cwd, target)
            continue
        script = _script(name, argv)
        if cwd is None or script is None:
            continue
        path = _join(cwd, script)
        if path:
            links.setdefault(path, linemap[command.start_byte])


def _script(name: str, argv: list) -> str | None:
    """The script a bash command runs, as written, or None."""
    if name in ("source", "."):
        return argv[0] if argv else None
    if "/" in name:
        return name
    if name in _PRINTERS:
        return None
    words = [name, *argv]
    for index, word in enumerate(words):
        if word is None:
            continue
        if word == "run" and index and words[index - 1] in _RUNNERS:
            operand = next(
                (w for w in words[index + 1 :] if w is None or not w.startswith("-")), None
            )
            if operand and "/" in operand:
                return operand
        elif _INTERPRETER.fullmatch(posixpath.basename(word)):
            return _after_interpreter(posixpath.basename(word), words[index + 1 :])
    return None


def _after_interpreter(interpreter: str, rest: list) -> str | None:
    """The first word after an interpreter that is not an option."""
    for index, word in enumerate(rest):
        if word is None:
            return None
        if word == "-m" and interpreter.startswith("python"):
            module = rest[index + 1] if index + 1 < len(rest) else None
            return None if module is None else module.replace(".", "/") + ".py"
        if word.startswith("-"):
            if interpreter in ("bash", "sh", "zsh"):
                inline = "c" in word and not word.startswith("--")
            else:
                inline = word in _INLINE
            if inline:
                return None
            continue
        return word if _SCRIPT_FILE.search(word) else None
    return None


def _join(base: str, rel: str) -> str | None:
    """``rel`` from ``base``, or None when it leaves the repo."""
    path = posixpath.normpath(posixpath.join(base or ".", rel))
    if path == ".." or path.startswith(("../", "/")):
        return None
    return "" if path == "." else path


def _word(token: str | None) -> str | None:
    """A bash word with its quotes removed, or None when it depends
    on a variable, a glob, a substitution or an escape.
    """
    if token is None or _UNREADABLE.search(token):
        return None
    if len(token) >= 2 and token[0] == token[-1] and token[0] in "\"'":
        token = token[1:-1]
    if any(char in token for char in "\"'\\"):
        return None
    return token


def _text(source: bytes, node) -> str | None:
    if node is None:
        return None
    return source[node.start_byte : node.end_byte].decode("utf-8", "replace")


def _commands(root):
    """Command nodes in source order, not heredoc bodies."""
    stack = [root]
    while stack:
        node = stack.pop()
        if node.type == "heredoc_body":
            continue
        if node.type == "command":
            yield node
        stack.extend(reversed(node.children))


def _mapping_of(node):
    return None if node is None else _yaml_mapping(node)


def _child_mapping(raw, mapping, key):
    pair = None if mapping is None else _yaml_pair(raw, mapping, key)
    return None if pair is None else _mapping_of(pair.child_by_field_name("value"))


def _run_defaults(raw, mapping):
    """The `defaults: run:` mapping of a workflow or job, or None."""
    return _child_mapping(raw, _child_mapping(raw, mapping, "defaults"), "run")


def _pair(raw, mapping, key):
    return None if mapping is None else _yaml_pair(raw, mapping, key)


def _steps(raw, job):
    """The step mappings of a job, in order."""
    pair = _pair(raw, job, "steps")
    sequence = _block(pair.child_by_field_name("value") if pair else None, "block_sequence")
    if sequence is None:
        return []
    items = (_mapping_of(item) for item in sequence.children if item.type == "block_sequence_item")
    return [step for step in items if step is not None]


def _block(node, kind: str):
    """The block node of ``kind`` under a value node, or None."""
    if node is None:
        return None
    for child in node.children:
        if child.type == kind:
            return child
        if child.type == "block_node":
            found = _block(child, kind)
            if found is not None:
                return found
    return None


def _setting(raw, key: str, mappings) -> tuple[bool, str | None]:
    """The first value of ``key`` among ``mappings``, as (found, text).
    The text is None when the value is not a plain or quoted scalar.
    """
    for mapping in mappings:
        pair = _pair(raw, mapping, key)
        if pair is not None:
            pieces = _pieces(raw, pair)
            if pieces is None:
                return True, None
            return True, b"".join(piece for piece, _ in pieces).decode("utf-8", "replace")
    return False, None


def _pieces(raw: bytes, pair) -> list[tuple[bytes, int]] | None:
    """A pair's scalar value as (bytes, source line) pieces, or None.

    Folding joins the lines of a plain or quoted scalar with a space,
    and a `>` block does the same. A `|` block keeps its line breaks.
    Each piece knows its source line, so a command maps to its line.
    """
    value = pair.child_by_field_name("value")
    node = None
    if value is not None and value.type == "block_node":
        node = next((c for c in value.children if c.type == "block_scalar"), None)
    elif value is not None and value.type == "flow_node" and value.children:
        node = value.children[0]
    if node is None:
        return None
    if node.type == "block_scalar":
        return _block_pieces(raw, node, pair.start_point[1])
    if node.type in _FLOW_SCALARS:
        return _flow_pieces(raw, node)
    return None


def _flow_pieces(raw: bytes, node) -> list[tuple[bytes, int]]:
    text = raw[node.start_byte : node.end_byte]
    if node.type == "double_quote_scalar":
        text = re.sub(rb'\\(["\\/])', rb"\1", text[1:-1])
    elif node.type == "single_quote_scalar":
        text = text[1:-1].replace(b"''", b"'")
    first = node.start_point[0] + 1
    pieces = []
    for offset, line in enumerate(text.split(b"\n")):
        if offset:
            pieces.append((b" ", first + offset - 1))
        pieces.append((line.strip(), first + offset))
    return pieces


def _block_pieces(raw: bytes, node, key_column: int) -> list[tuple[bytes, int]]:
    lines = raw[node.start_byte : node.end_byte].split(b"\n")
    header, body = lines[0], lines[1:]
    folded = header.lstrip()[:1] == b">"
    digit = re.search(rb"\d", header)
    if digit:
        indent = key_column + int(digit.group())
    else:
        indent = min(
            (len(line) - len(line.lstrip(b" ")) for line in body if line.strip()), default=0
        )
    first = node.start_point[0] + 2
    pieces: list[tuple[bytes, int]] = []
    previous = b""
    for offset, line in enumerate(body):
        content = line[indent:].rstrip(b"\r") if line.strip() else b""
        if offset:
            joined = b" " if folded and previous and content else b"\n"
            pieces.append((joined, first + offset - 1))
        pieces.append((content, first + offset))
        previous = content
    return pieces
