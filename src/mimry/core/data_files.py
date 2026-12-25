"""Symbols for data files: YAML, JSON, TOML, XML and Terraform (HCL).

These files are searched by the names they give things: mapping keys,
TOML tables, XML ids, and Terraform blocks and references. Values are
never symbols, so a secret stored as a value is never indexed.

Each extract_* function takes a parsed tree and the source bytes it
was parsed from, and returns the shape core.languages.extract() returns.
"""

from __future__ import annotations

import json
import re
from pathlib import PurePath
from typing import Any

DATA_LANGUAGES = frozenset(("yaml", "json", "toml", "xml", "hcl"))
# Languages whose files over the size limit keep no symbols: the data
# formats, and SQL dumps, which are mostly INSERT rows.
SIZE_LIMITED_LANGUAGES = DATA_LANGUAGES | frozenset(("sql",))
# Files above this size get no symbols. They stay text-searchable.
MAX_SYMBOL_BYTES = 256 * 1024
# Generated lock files. Their keys are not worth symbols.
_LOCK_NAMES = frozenset(
    (
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "poetry.lock",
        "Cargo.lock",
        "composer.lock",
    )
)
_PAIR_TYPES = frozenset(("block_mapping_pair", "flow_pair"))
_SEQUENCE_TYPES = frozenset(("block_sequence", "flow_sequence"))
_TOML_KEY_TYPES = frozenset(("bare_key", "quoted_key", "dotted_key"))
_XML_START_TYPES = frozenset(("STag", "EmptyElemTag"))
_XML_ID_ATTRIBUTES = ("android:id", "id", "name")
# Terraform roots that are built in, not a block of the module.
_HCL_BUILTIN_ROOTS = frozenset(("each", "count", "path", "self", "terraform"))
# Block types named by one label, and the prefix their symbol takes.
_HCL_SINGLE_LABEL = {
    "module": "module",
    "variable": "var",
    "output": "output",
    "provider": "provider",
}


def is_ci_workflow(path: PurePath) -> bool:
    """A GitHub Actions workflow: YAML directly in .github/workflows."""
    return (
        path.suffix.lower() in (".yml", ".yaml")
        and path.parent.name == "workflows"
        and path.parent.parent.name == ".github"
    )


def symbols_allowed(name: str, size: int) -> bool:
    """Whether a data file of this name and size gets symbols."""
    if name in _LOCK_NAMES or name.endswith(".min.json"):
        return False
    return size <= MAX_SYMBOL_BYTES


def _text(raw: bytes, node) -> str:
    return raw[node.start_byte : node.end_byte].decode("utf-8", "replace")


def _symbol(name: str, kind: str, node, through=None) -> dict:
    """A symbol over ``node``'s lines, down to ``through``'s last line.
    A node that ends at column 0 ends on the line before it.
    """
    last = node if through is None else through
    start = node.start_point[0] + 1
    end = last.end_point[0] + 1
    if last.end_point[1] == 0 and end > start:
        end -= 1
    return {
        "name": name,
        "kind": kind,
        "line_start": start,
        "line_end": end,
        "exported": False,
    }


def _result(definitions: list[dict], imports=(), calls=()) -> dict:
    return {
        "definitions": definitions,
        "imports": list(imports),
        "calls": list(calls),
        "inherits": [],
    }


def _add_unique(definitions: list[dict], seen: set, name: str, kind, node, through=None):
    """Append a symbol unless its name is taken; the first one wins."""
    if name and name not in seen:
        seen.add(name)
        definitions.append(_symbol(name, kind, node, through))


# YAML. Mapping keys to depth two, sequences excluded, every document.
def _yaml_scalar(raw: bytes, node) -> str | None:
    """Text of a plain or quoted key or value, or None for anything
    else (anchors, aliases, tags, block scalars, collections).
    """
    if node is None:
        return None
    text = _text(raw, node).strip()
    if not text or text[0] in "&*!|>[{" or text == "<<":
        return None
    if text[0] in "\"'" and len(text) >= 2 and text[-1] == text[0]:
        return text[1:-1]
    return text


def _yaml_keys(node, raw: bytes, prefix: tuple, out: list[dict]):
    for child in node.children:
        if child.type in _PAIR_TYPES:
            name = _yaml_scalar(raw, child.child_by_field_name("key"))
            if name is None:
                continue
            path = (*prefix, name)
            if len(path) > 2:
                continue
            out.append(_symbol(".".join(path), "key", child))
            value = child.child_by_field_name("value")
            if len(path) == 1 and value is not None:
                _yaml_keys(value, raw, path, out)
        elif child.type not in _SEQUENCE_TYPES:
            _yaml_keys(child, raw, prefix, out)


def _yaml_mapping(node):
    """The block mapping under a document or value node, or None."""
    for child in node.children:
        if child.type == "block_mapping":
            return child
        if child.type == "block_node":
            found = _yaml_mapping(child)
            if found is not None:
                return found
    return None


def _yaml_plain_value(raw: bytes, pair) -> str | None:
    """A pair's value when it is a plain scalar, or None."""
    value = pair.child_by_field_name("value")
    if value is None or value.type != "flow_node" or not value.children:
        return None
    if value.children[0].type != "plain_scalar":
        return None
    return _text(raw, value).strip()


def _yaml_pair(raw: bytes, mapping, key: str):
    for pair in mapping.children:
        if pair.type in _PAIR_TYPES:
            if _yaml_scalar(raw, pair.child_by_field_name("key")) == key:
                return pair
    return None


def _yaml_resource(raw: bytes, document):
    """`<kind>/<name>` for a Kubernetes-style document, or None."""
    mapping = _yaml_mapping(document)
    if mapping is None:
        return None
    kind_pair = _yaml_pair(raw, mapping, "kind")
    metadata = _yaml_pair(raw, mapping, "metadata")
    if kind_pair is None or metadata is None:
        return None
    kind = _yaml_plain_value(raw, kind_pair)
    value = metadata.child_by_field_name("value")
    meta = _yaml_mapping(value) if value is not None else None
    name_pair = _yaml_pair(raw, meta, "name") if meta is not None else None
    name = _yaml_plain_value(raw, name_pair) if name_pair is not None else None
    if not kind or not name:
        return None
    return _symbol(f"{kind}/{name}", "resource", document)


# Helm and other template actions. Blanking them lets the YAML around
# them parse, so the keys after the first action survive.
_TEMPLATE_COMMENT_OPEN = re.compile(rb"-?\s*/\*")
_TEMPLATE_KEY_NEXT = re.compile(rb"[ \t]*:(?:[ \t\r\n]|$)")
_NOT_LINE_BREAK = re.compile(rb"[^\r\n]")


def _action_end(raw: bytes, body: int) -> int:
    """Offset just past the template action whose body starts at
    ``body``, or -1 when it never closes. A comment action closes at
    its ``*/``, so a ``}}`` inside the comment does not end it.
    """
    comment = _TEMPLATE_COMMENT_OPEN.match(raw, body)
    if comment is not None:
        star = raw.find(b"*/", comment.end())
        if star < 0:
            return -1
        body = star + 2
    # ponytail: a "}}" inside a string literal ends the action early.
    # Rare in charts; skip string literals if it ever bites.
    close = raw.find(b"}}", body)
    return -1 if close < 0 else close + 2


def blank_template_actions(raw: bytes) -> bytes:
    """``raw`` with every ``{{ ... }}`` action turned into spaces.

    Newlines stay and every byte keeps its place, so byte offsets and
    line numbers hold. An action used as a key (followed by ``:``) is
    filled with ``x`` instead, so its line still has a key and the
    keys after it still parse. An action that never closes is left as
    it is, and so is the rest of the text: no later action can close.
    """
    if b"{{" not in raw:
        return raw
    out = bytearray(raw)
    pos = 0
    while (start := raw.find(b"{{", pos)) >= 0:
        end = _action_end(raw, start + 2)
        if end < 0:
            break
        filler = b"x" if _TEMPLATE_KEY_NEXT.match(raw, end) else b" "
        out[start:end] = _NOT_LINE_BREAK.sub(filler, raw[start:end])
        pos = end
    return bytes(out)


def extract_yaml(root, raw: bytes) -> dict:
    """``root`` parses the blanked text, ``raw`` is the source. Names
    are read from ``raw``, so a quoted key keeps its template text.
    """
    definitions: list[dict] = []
    # A stream holds one child per document. After a parse error the
    # root can be the error node itself, standing for the one document.
    documents = root.children if root.type == "stream" else [root]
    for document in documents:
        if document.type == "comment":
            continue
        _yaml_keys(document, raw, (), definitions)
        resource = _yaml_resource(raw, document)
        if resource is not None:
            definitions.append(resource)
    return _result(definitions)


# JSON read as data: a BOM, nesting past the json module's limit, and
# (for JSONC) comments and trailing commas. Each failure is a
# ValueError. Strings come first in each pattern, so a marker inside
# one is kept.
_JSON_COMMENT = re.compile(r'"(?:\\.|[^"\\])*"|//[^\n]*|/\*.*?\*/', re.S)
_JSON_TRAILING_COMMA = re.compile(r'"(?:\\.|[^"\\])*"|,(?=\s*[}\]])')


def _strings_only(found: re.Match) -> str:
    text = found.group()
    return text if text.startswith('"') else ""


def loads_json(text: str) -> Any:
    """Parse strict JSON; a leading BOM is ignored."""
    try:
        return json.loads(text.removeprefix("\ufeff"))
    except RecursionError as exc:
        raise ValueError("JSON nested too deeply") from exc


def loads_jsonc(text: str) -> Any:
    """Parse JSON with comments and trailing commas, as tsconfig.json
    and editor settings allow. Raises ValueError when it cannot.
    """
    text = _JSON_COMMENT.sub(_strings_only, text.removeprefix("\ufeff"))
    return loads_json(_JSON_TRAILING_COMMA.sub(_strings_only, text))


# JSON. Object keys to depth two. A top-level array gives nothing.
def _json_key(raw: bytes, node) -> str | None:
    if node is None or node.type != "string":
        return None
    try:
        value = json.loads(_text(raw, node))
    except ValueError:
        return None
    return value if isinstance(value, str) else None


def _json_keys(node, raw: bytes, prefix: tuple, out: list[dict]):
    for child in node.children:
        if child.type == "pair":
            name = _json_key(raw, child.child_by_field_name("key"))
            if name is None:
                continue
            path = (*prefix, name)
            if len(path) > 2:
                continue
            out.append(_symbol(".".join(path), "key", child))
            value = child.child_by_field_name("value")
            # Only an object holds keys; an array's objects do not.
            if len(path) == 1 and value is not None and value.type == "object":
                _json_keys(value, raw, path, out)
        elif child.type != "array":
            _json_keys(child, raw, prefix, out)


def extract_json(root, raw: bytes) -> dict:
    definitions: list[dict] = []
    _json_keys(root, raw, (), definitions)
    return _result(definitions)


# TOML. Table headers, and the keys directly in each table.
def _toml_key(raw: bytes, node) -> str | None:
    if node is None:
        return None
    if node.type == "dotted_key":
        parts = [_toml_key(raw, part) for part in node.named_children]
        return None if not parts or None in parts else ".".join(parts)
    if node.type not in ("bare_key", "quoted_key"):
        return None
    text = _text(raw, node).strip()
    if node.type == "quoted_key" and len(text) >= 2:
        return text[1:-1]
    return text


def _toml_key_child(node):
    return next((c for c in node.named_children if c.type in _TOML_KEY_TYPES), None)


def extract_toml(root, raw: bytes) -> dict:
    definitions: list[dict] = []
    seen: set[str] = set()

    def add_pair(scope: str, pair) -> None:
        name = _toml_key(raw, _toml_key_child(pair))
        if name is not None:
            full = f"{scope}.{name}" if scope else name
            _add_unique(definitions, seen, full, "key", pair)

    def table_end(table):
        """The table's last pair, or its header when it has none, so a
        table does not run on into the blank lines before the next one.
        """
        pairs = [c for c in table.named_children if c.type == "pair"]
        if pairs:
            return pairs[-1]
        return _toml_key_child(table) or table

    scope: str | None = ""
    for child in root.named_children:
        if child.type == "pair":
            if scope is not None:
                add_pair(scope, child)
        elif child.type in ("table", "table_array_element"):
            scope = _toml_key(raw, _toml_key_child(child))
            if scope is None:
                continue
            _add_unique(definitions, seen, scope, "key", child, table_end(child))
            for pair in child.named_children:
                if pair.type == "pair":
                    add_pair(scope, pair)
    return _result(definitions)


# XML. Elements with an id or name, Maven coordinates, and imports.
def _xml_elements(root):
    """Every element, in document order."""
    stack = [root]
    while stack:
        node = stack.pop()
        if node.type == "element":
            yield node
        stack.extend(reversed(node.children))


def _xml_start(element):
    return next((c for c in element.children if c.type in _XML_START_TYPES), None)


def _xml_name(raw: bytes, node) -> str | None:
    name = next((c for c in node.named_children if c.type == "Name"), None)
    return _text(raw, name) if name is not None else None


def _xml_attributes(raw: bytes, start) -> dict[str, str]:
    attributes = {}
    for child in start.named_children:
        if child.type != "Attribute":
            continue
        name = _xml_name(raw, child)
        value = next((c for c in child.named_children if c.type == "AttValue"), None)
        if name is None or value is None:
            continue
        attributes[name] = _text(raw, value).strip()[1:-1]
    return attributes


def _xml_child_elements(element):
    for child in element.children:
        if child.type == "content":
            yield from (c for c in child.children if c.type == "element")


def _xml_element_text(raw: bytes, element) -> str | None:
    """Text directly inside ``element``, or None when it is empty."""
    content = next((c for c in element.children if c.type == "content"), None)
    if content is None:
        return None
    text = "".join(_text(raw, c) for c in content.children if c.type == "CharData")
    return text.strip() or None


def _xml_child_text(raw: bytes, element, tag: str) -> str | None:
    """Text of the first direct child element named ``tag``."""
    for child in _xml_child_elements(element):
        start = _xml_start(child)
        if start is None or _xml_name(raw, start) != tag:
            continue
        return _xml_element_text(raw, child)
    return None


def _xml_local(value: str) -> bool:
    return bool(value) and "://" not in value and not value.startswith("//")


def _xml_imports(tag: str, attributes: dict, line: int, msbuild: bool = False) -> list[dict]:
    values = []
    if tag == "import" and "resource" in attributes:
        values.append(attributes["resource"])
    if tag == "include":
        values.extend(attributes[key] for key in ("file", "href") if key in attributes)
    if "xsi:schemaLocation" in attributes:
        # Pairs of namespace and location; keep the locations.
        values.extend(attributes["xsi:schemaLocation"].split()[1::2])
    if "xsi:noNamespaceSchemaLocation" in attributes:
        values.append(attributes["xsi:noNamespaceSchemaLocation"])
    # A PackageReference names a package, not a file: no import.
    if msbuild and tag == "ProjectReference" and "Include" in attributes:
        values.append(attributes["Include"])
    return [{"module": v, "line": line} for v in values if _xml_local(v)]


# MSBuild project and props files, Directory.Build.props included.
_MSBUILD_SUFFIXES = (".csproj", ".fsproj", ".vbproj", ".props", ".targets")


# NuGet packages a project references or pins (#642). Include or Update
# names the package; several names may share one ";" list.
_MSBUILD_PACKAGE_TAGS = frozenset(("PackageReference", "PackageVersion"))


def _msbuild_package(element, attributes: dict, definitions: list[dict], seen: set[str]) -> None:
    for name in (attributes.get("Include") or attributes.get("Update") or "").split(";"):
        _add_unique(definitions, seen, name.strip(), "package", element)


def _msbuild_properties(raw: bytes, group, definitions: list[dict], seen: set[str]) -> None:
    """Each property in a PropertyGroup, named by its tag."""
    for child in _xml_child_elements(group):
        start = _xml_start(child)
        if start is not None:
            _add_unique(definitions, seen, _xml_name(raw, start) or "", "key", child)


def _plist_keys(raw: bytes, plist, definitions: list[dict], seen: set[str]) -> None:
    """Keys of the top-level dict only: depth one."""
    for child in _xml_child_elements(plist):
        start = _xml_start(child)
        if start is None or _xml_name(raw, start) != "dict":
            continue
        for key in _xml_child_elements(child):
            key_start = _xml_start(key)
            if key_start is None or _xml_name(raw, key_start) != "key":
                continue
            _add_unique(definitions, seen, _xml_element_text(raw, key) or "", "key", key)


def extract_xml(root, raw: bytes, filename: str) -> dict:
    definitions: list[dict] = []
    imports: list[dict] = []
    seen: set[str] = set()
    lower = filename.lower()
    msbuild = lower.endswith(_MSBUILD_SUFFIXES)
    plist = lower.endswith(".plist")
    xaml = lower.endswith(".xaml")
    for index, element in enumerate(_xml_elements(root)):
        start = _xml_start(element)
        if start is None:
            continue
        tag = _xml_name(raw, start)
        attributes = _xml_attributes(raw, start)
        if index == 0 and filename == "pom.xml" and tag == "project":
            _maven_resource(raw, element, definitions)
        if index == 0 and plist and tag == "plist":
            _plist_keys(raw, element, definitions, seen)
        if msbuild and tag == "PropertyGroup":
            _msbuild_properties(raw, element, definitions, seen)
        if msbuild and tag in _MSBUILD_PACKAGE_TAGS:
            _msbuild_package(element, attributes, definitions, seen)
        # Each kind adds its names: "Name" on an MSBuild Target, and
        # "x:Name" and "x:Key" in XAML. Other files keep id and name.
        names = _XML_ID_ATTRIBUTES
        if xaml:
            names = (*names, "x:Name", "x:Key")
        if msbuild and tag == "Target":
            names = (*names, "Name")
        for attribute in names:
            value = attributes.get(attribute, "")
            if value:
                # Android writes ids as "@+id/name".
                if value.startswith("@"):
                    value = value.rsplit("/", 1)[-1]
                _add_unique(definitions, seen, value, "key", element)
                break
        imports.extend(_xml_imports(tag or "", attributes, element.start_point[0] + 1, msbuild))
    return _result(definitions, imports=imports)


def _maven_resource(raw: bytes, project, definitions: list[dict]) -> None:
    """groupId:artifactId of a pom, the group falling back to parent."""
    artifact = _xml_child_text(raw, project, "artifactId")
    group = _xml_child_text(raw, project, "groupId")
    if group is None:
        for child in _xml_child_elements(project):
            start = _xml_start(child)
            if start is not None and _xml_name(raw, start) == "parent":
                group = _xml_child_text(raw, child, "groupId")
    if group and artifact:
        definitions.append(_symbol(f"{group}:{artifact}", "resource", project))


# Terraform (HCL). Blocks, and the references that read them.
def _hcl_label(raw: bytes, node) -> str | None:
    """The value of a quoted string with no interpolation, or None."""
    text = _text(raw, node).strip()
    if len(text) < 2 or text[0] != '"' or text[-1] != '"':
        return None
    if "${" in text or "%{" in text:
        return None
    return text[1:-1]


def _hcl_identifier(raw: bytes, node) -> str | None:
    child = next((c for c in node.children if c.type == "identifier"), None)
    return _text(raw, child) if child is not None else None


def _hcl_block_names(raw: bytes, block) -> list[tuple[str, str, object]]:
    """(symbol name, kind, node) for each symbol one block defines. The
    kind is the block type: resource, data, module, variable, output,
    provider, or local for each entry of a locals block."""
    kind = _hcl_identifier(raw, block)
    labels = [_hcl_label(raw, c) for c in block.children if c.type == "string_lit"]
    if any(label is None for label in labels):
        return []
    if kind == "locals":
        body = next((c for c in block.children if c.type == "body"), None)
        if body is None:
            return []
        return [
            (f"local.{_hcl_identifier(raw, attr)}", "local", attr)
            for attr in body.children
            if attr.type == "attribute" and _hcl_identifier(raw, attr)
        ]
    if kind in ("resource", "data") and len(labels) == 2:
        prefix = "data." if kind == "data" else ""
        return [(f"{prefix}{labels[0]}.{labels[1]}", kind, block)]
    if kind in _HCL_SINGLE_LABEL and len(labels) == 1:
        return [(f"{_HCL_SINGLE_LABEL[kind]}.{labels[0]}", kind, block)]
    return []


def _hcl_module_source(raw: bytes, block) -> list[dict]:
    """A module block's local `source` (./ or ../), or nothing."""
    body = next((c for c in block.children if c.type == "body"), None)
    if body is None:
        return []
    for attr in body.children:
        if attr.type != "attribute" or _hcl_identifier(raw, attr) != "source":
            continue
        expression = next((c for c in attr.children if c.type == "expression"), None)
        value = _hcl_label(raw, expression) if expression is not None else None
        if value and value.startswith(("./", "../")):
            return [{"module": value, "line": attr.start_point[0] + 1}]
    return []


def _hcl_references(root, raw: bytes) -> list[dict]:
    """Each `root.attr` read in an expression, as the name it reads:
    var.x, local.x, module.x, data.t.n, and a resource's t.n.
    """
    calls: list[dict] = []
    seen: set[tuple[str, int]] = set()
    stack = [root]
    while stack:
        node = stack.pop()
        children = node.children
        stack.extend(reversed(children))
        for index, child in enumerate(children):
            if child.type != "variable_expr":
                continue
            root_name = _text(raw, child).strip()
            if root_name in _HCL_BUILTIN_ROOTS:
                continue
            depth = 3 if root_name == "data" else 2
            chain = []
            for sibling in children[index + 1 :]:
                if sibling.type != "get_attr" or len(chain) == depth - 1:
                    break
                chain.append(_hcl_identifier(raw, sibling))
            if len(chain) != depth - 1 or None in chain:
                continue
            name = ".".join([root_name, *chain])
            line = child.start_point[0] + 1
            if (name, line) not in seen:
                seen.add((name, line))
                calls.append({"name": name, "line": line})
    return calls


def extract_hcl(root, raw: bytes) -> dict:
    definitions: list[dict] = []
    imports: list[dict] = []
    seen: set[str] = set()
    for body in root.children:
        if body.type != "body":
            continue
        for block in body.children:
            if block.type != "block":
                continue
            for name, kind, node in _hcl_block_names(raw, block):
                _add_unique(definitions, seen, name, kind, node)
            imports.extend(_hcl_module_source(raw, block))
    return _result(definitions, imports=imports, calls=_hcl_references(root, raw))


# Package manifests (#642). Each dependency is a symbol named by its
# package, on the line that declares it. The version is not stored:
# a symbol has no detail field, and the file's text already has it.
_NPM_DEPENDENCY_SECTIONS = frozenset(
    ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies")
)
# A PEP 508 requirement starts with its project name.
_PEP508_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def is_requirements_name(name: str) -> bool:
    """requirements.txt and requirements-dev.txt and the like."""
    return name.startswith("requirements") and name.endswith(".txt")


def extract_package_json(root, raw: bytes) -> list[dict]:
    """Names under the npm dependency sections of the top object."""
    definitions: list[dict] = []
    seen: set[str] = set()
    top = next((c for c in root.named_children if c.type == "object"), None)
    for pair in top.named_children if top is not None else ():
        if pair.type != "pair":
            continue
        section = _json_key(raw, pair.child_by_field_name("key"))
        value = pair.child_by_field_name("value")
        if section not in _NPM_DEPENDENCY_SECTIONS or value is None or value.type != "object":
            continue
        for dep in value.named_children:
            if dep.type == "pair":
                name = _json_key(raw, dep.child_by_field_name("key"))
                _add_unique(definitions, seen, name or "", "package", dep)
    return definitions


def _toml_pairs(root, raw: bytes):
    """(dotted name, pair) for each pair, tables included."""
    scope = ""
    for child in root.named_children:
        if child.type == "pair":
            yield from _named_pair(scope, child, raw)
        elif child.type in ("table", "table_array_element"):
            scope = _toml_key(raw, _toml_key_child(child))
            if scope is None:
                continue
            for pair in child.named_children:
                if pair.type == "pair":
                    yield from _named_pair(scope, pair, raw)


def _named_pair(scope: str, pair, raw: bytes):
    name = _toml_key(raw, _toml_key_child(pair))
    if name is not None:
        yield (f"{scope}.{name}" if scope else name), pair


def _toml_value(pair):
    """A TOML pair has no value field: its last named child is it."""
    named = pair.named_children
    return named[-1] if len(named) > 1 else None


def _pep508_strings(raw: bytes, array, definitions: list[dict], seen: set[str]) -> None:
    for item in array.named_children:
        if item.type != "string":
            continue
        # Drop the opening quote; a package name needs no unescaping.
        match = _PEP508_NAME.match(_text(raw, item)[1:])
        if match:
            _add_unique(definitions, seen, match.group(0), "package", item)


def extract_pyproject_packages(root, raw: bytes) -> list[dict]:
    """[project] dependencies and optional-dependencies, and the
    [tool.poetry.dependencies] keys (python excluded).
    """
    definitions: list[dict] = []
    seen: set[str] = set()
    for full, pair in _toml_pairs(root, raw):
        value = _toml_value(pair)
        if value is None:
            continue
        if full == "project.dependencies" and value.type == "array":
            _pep508_strings(raw, value, definitions, seen)
        elif full.startswith("project.optional-dependencies."):
            if value.type == "array":
                _pep508_strings(raw, value, definitions, seen)
        elif full == "project.optional-dependencies" and value.type == "inline_table":
            for group in value.named_children:
                array = _toml_value(group) if group.type == "pair" else None
                if array is not None and array.type == "array":
                    _pep508_strings(raw, array, definitions, seen)
        elif full.startswith("tool.poetry.dependencies."):
            name = full.removeprefix("tool.poetry.dependencies.")
            if name and name != "python" and "." not in name:
                _add_unique(definitions, seen, name, "package", pair)
    return definitions


def extract_requirements(raw: bytes) -> list[dict]:
    """One package per requirement line. Comments, options such as -r or
    --index-url, and blank lines are skipped.
    """
    definitions: list[dict] = []
    seen: set[str] = set()
    for number, line in enumerate(raw.decode("utf-8", "replace").splitlines(), 1):
        body = re.split(r"\s+#", line, maxsplit=1)[0].strip()
        if not body or body.startswith("-"):
            continue
        match = _PEP508_NAME.match(body)
        if match and match.group(0) not in seen:
            seen.add(match.group(0))
            definitions.append(
                {
                    "name": match.group(0),
                    "kind": "package",
                    "line_start": number,
                    "line_end": number,
                    "exported": False,
                }
            )
    return definitions
