"""Receiver forms and declared types, read from tree-sitter trees.

A call `repo.find()` names what it is called on. The resolver needs
that receiver and the type a name is declared with, so `find` goes to
OrderRepo.find and not to an unrelated module function. Only the
languages in RECEIVER_LANGUAGES get these facts. Python reads its own
ast in the scanner.

Facts never hold source text beyond the names and forms below.
"""

from __future__ import annotations

RECEIVER_LANGUAGES = frozenset({"typescript", "tsx", "javascript", "csharp", "java", "go"})
# The per-file facts the call resolver reads.
RECEIVER_KEYS = (
    "types",
    "returns",
    "bound",
    "abstract",
    "go_package",
    "go_methods",
    "go_interfaces",
)

_FUNCTION_KINDS = frozenset(
    {
        "function_declaration",
        "generator_function_declaration",
        "method_definition",
        "arrow_function",
        "function_expression",
        "method_declaration",
        "constructor_declaration",
        "local_function_statement",
        "func_literal",
    }
)
_CLASS_KINDS = frozenset(
    {
        "class_declaration",
        "abstract_class_declaration",
        "interface_declaration",
        "struct_declaration",
        "record_declaration",
        "type_spec",
    }
)
_PARAMETER_KINDS = frozenset(
    {
        "required_parameter",
        "optional_parameter",
        "parameter",
        "formal_parameter",
        "parameter_declaration",
    }
)
_NAME_KINDS = frozenset({"type_identifier", "identifier"})
_TYPE_WRAPPERS = frozenset(
    {
        "type_annotation",
        "pointer_type",
        "nullable_type",
        "generic_type",
        "generic_name",
        "qualified_name",
        "scoped_type_identifier",
        "qualified_type",
        "union_type",
    }
)
_QUALIFIED_KINDS = frozenset({"qualified_name", "scoped_type_identifier", "qualified_type"})
_NULL_KINDS = frozenset({"predefined_type", "literal_type", "null", "undefined"})
_CALL_KINDS = frozenset({"call_expression", "invocation_expression", "method_invocation"})
_VALUE_WRAPPERS = frozenset(
    {"await_expression", "parenthesized_expression", "non_null_expression"}
)
_PLAIN_NAME_KINDS = frozenset({"identifier", "field_identifier", "property_identifier"})
# `await f()` gives the T of these.
_AWAITED = frozenset({"Promise", "Task", "ValueTask"})
_RETURN_FIELDS = {"go": "result", "java": "type", "csharp": "returns"}
_SIGNATURE_KINDS = frozenset(
    {"method_signature", "abstract_method_signature", "function_signature", "method_elem"}
)
# A longer chain `a().b().c()...` is an unknown receiver.
MAX_CHAIN = 6


def _text(source: bytes, node) -> str:
    return source[node.start_byte : node.end_byte].decode("utf-8", "replace")


def _type_name(source: bytes, node) -> str | None:
    """The class a type node names, its generic arguments and pointer
    dropped. A union names its one non-null member, and nothing when
    it has two."""
    if node is None:
        return None
    if node.type in _NAME_KINDS:
        return _text(source, node)
    if node.type == "qualified_type":
        # Go: `pkg.Type`. The package tells two types of a name apart.
        return _text(source, node)
    if node.type not in _TYPE_WRAPPERS:
        return None
    children = [c for c in node.named_children if "argument" not in c.type]
    if node.type == "union_type":
        members = [c for c in children if c.type not in _NULL_KINDS]
        return _type_name(source, members[0]) if len(members) == 1 else None
    if not children:
        return None
    return _type_name(source, children[-1] if node.type in _QUALIFIED_KINDS else children[0])


def _new_type(source: bytes, value) -> str | None:
    """T from `new T(...)`, C# and Java `new T(...)`, or Go `T{}`."""
    if value is None:
        return None
    if value.type == "new_expression":
        return _type_name(source, value.child_by_field_name("constructor"))
    if value.type == "object_creation_expression":
        return _type_name(source, value.child_by_field_name("type"))
    if value.type == "composite_literal":
        return _type_name(source, value.child_by_field_name("type"))
    if value.type == "unary_expression" and value.child_by_field_name("operand") is not None:
        return _new_type(source, value.child_by_field_name("operand"))
    return None


def _unwrapped(value):
    """`f()` from `await f()`, `(f())` and `f()!`."""
    while value is not None and value.type in _VALUE_WRAPPERS and value.named_child_count:
        value = value.named_children[0]
    return value


def _callee_name(lang: str, node):
    """The name node of the function a call node calls, or None."""
    callee = node if lang == "java" else node.child_by_field_name("function")
    if callee is not None and callee.type == "conditional_access_expression":
        callee = callee.named_children[-1]
    if callee is None or callee.type == "identifier":
        return callee
    for field in ("name", "field", "property"):
        name = callee.child_by_field_name(field)
        if name is not None:
            return name if name.type in _PLAIN_NAME_KINDS else None
    return None


def _call_form(lang: str, node, source: bytes, depth: int = 0) -> str:
    """`name()` or `<receiver>.name()` for a call node, which stands for
    what that function returns, or "?"."""
    name = _callee_name(lang, node)
    if name is None or depth >= MAX_CHAIN:
        return "?"
    receiver = call_receiver(lang, node, source, depth + 1)
    if receiver == "?":
        return "?"
    callee = node.child_by_field_name("object" if lang == "java" else "function")
    if receiver is None and callee is not None and callee.type != "identifier":
        receiver = "this"
    return f"{receiver}.{_text(source, name)}()" if receiver else f"{_text(source, name)}()"


def _value_type(lang: str, source: bytes, value) -> str | None:
    """The type of an initializer: T of `new T()`, or the form of the
    call whose return type it has."""
    value = _unwrapped(value)
    if value is None:
        return None
    if value.type not in _CALL_KINDS:
        return _new_type(source, value)
    form = _call_form(lang, value, source)
    arguments = value.child_by_field_name("arguments")
    if form == "new()" and lang == "go" and arguments.named_child_count == 1:
        return _type_name(source, arguments.named_children[0])
    # `require("./x")` binds a module, see _bound_names.
    return None if form in ("?", "require()") else form


def _ts_declarations(node, source: bytes, args: dict):
    """(name, type, is_field) for the TypeScript and JavaScript nodes
    that declare one. ``args`` maps the parameters of the enclosing
    function to their types, for `this.x = param`."""
    kind = node.type
    if kind in ("required_parameter", "optional_parameter"):
        name = node.child_by_field_name("pattern")
        if name is None or name.type != "identifier":
            return
        declared = _type_name(source, node.child_by_field_name("type"))
        # A constructor parameter with an access modifier is a field.
        is_field = any(c.type in ("accessibility_modifier", "readonly") for c in node.children)
        yield _text(source, name), declared, is_field
    elif kind in ("public_field_definition", "field_definition"):
        name = node.child_by_field_name("name")
        declared = _type_name(source, node.child_by_field_name("type"))
        value = node.child_by_field_name("value")
        declared = declared or _value_type("typescript", source, value)
        if name is not None:
            yield _text(source, name), declared, True
    elif kind == "variable_declarator":
        name = node.child_by_field_name("name")
        declared = _type_name(source, node.child_by_field_name("type"))
        value = node.child_by_field_name("value")
        declared = declared or _value_type("typescript", source, value)
        if name is not None and name.type == "identifier":
            yield _text(source, name), declared, False
    elif kind == "assignment_expression":
        left = node.child_by_field_name("left")
        right = node.child_by_field_name("right")
        if left is None or right is None or left.type != "member_expression":
            return
        if left.child_by_field_name("object").type != "this":
            return
        value = _value_type("typescript", source, right)
        if value is None and right.type == "identifier":
            value = args.get(_text(source, right))
        member = left.child_by_field_name("property")
        if value and member is not None:
            yield _text(source, member), value, True


def _csharp_declarations(node, source: bytes, args: dict):
    kind = node.type
    if kind == "variable_declaration":
        is_field = node.parent is not None and node.parent.type == "field_declaration"
        declared = _type_name(source, node.child_by_field_name("type"))
        for declarator in node.named_children:
            if declarator.type != "variable_declarator":
                continue
            name = declarator.child_by_field_name("name")
            # C# has no value field: the initializer is a child.
            initializer = next(
                (
                    c
                    for c in declarator.named_children
                    if c.type == "object_creation_expression"
                    or c.type in _CALL_KINDS | _VALUE_WRAPPERS
                ),
                None,
            )
            if name is not None:
                value_type = declared or _value_type("csharp", source, initializer)
                yield _text(source, name), value_type, is_field
    elif kind in ("parameter", "property_declaration"):
        name = node.child_by_field_name("name")
        declared = _type_name(source, node.child_by_field_name("type"))
        # A primary-constructor parameter is a field of its class.
        in_class_header = (
            node.parent is not None
            and node.parent.type == "parameter_list"
            and node.parent.parent is not None
            and node.parent.parent.type in _CLASS_KINDS
        )
        if name is not None:
            is_field = kind == "property_declaration" or in_class_header
            yield _text(source, name), declared, is_field


def _java_declarations(node, source: bytes, args: dict):
    kind = node.type
    if kind in ("field_declaration", "local_variable_declaration"):
        declared = _type_name(source, node.child_by_field_name("type"))
        for declarator in node.named_children:
            if declarator.type != "variable_declarator":
                continue
            name = declarator.child_by_field_name("name")
            value_type = _value_type("java", source, declarator.child_by_field_name("value"))
            if name is not None:
                own = None if declared == "var" else declared
                yield _text(source, name), own or value_type, kind == "field_declaration"
    elif kind == "formal_parameter":
        name = node.child_by_field_name("name")
        if name is not None:
            yield _text(source, name), _type_name(source, node.child_by_field_name("type")), False


def _go_declarations(node, source: bytes, args: dict):
    kind = node.type
    if kind in ("parameter_declaration", "var_spec"):
        declared = _type_name(source, node.child_by_field_name("type"))
        names = [n for n in node.children_by_field_name("name") if n.type == "identifier"]
        values = node.child_by_field_name("value")
        if declared is None and values is not None:
            yield from _go_assigned(source, names, values)
            return
        for name in names:
            yield _text(source, name), declared, False
    elif kind == "short_var_declaration":
        left = node.child_by_field_name("left")
        right = node.child_by_field_name("right")
        if left is None or right is None:
            return
        names = [c for c in left.named_children if c.type == "identifier"]
        yield from _go_assigned(source, names, right)
    elif kind == "field_declaration":
        declared = _type_name(source, node.child_by_field_name("type"))
        for name in node.children_by_field_name("name"):
            yield _text(source, name), declared, True


def _go_assigned(source: bytes, names: list, right):
    values = right.named_children
    for i, name in enumerate(names):
        # `x, err := f()`: "returns" holds the type of the first value.
        value = values[i] if len(values) == len(names) or i == 0 else None
        yield _text(source, name), _value_type("go", source, value), False


_DECLARATIONS = {
    "typescript": _ts_declarations,
    "tsx": _ts_declarations,
    "javascript": _ts_declarations,
    "csharp": _csharp_declarations,
    "java": _java_declarations,
    "go": _go_declarations,
}


def _string(source: bytes, node) -> str:
    return _text(source, node).strip("\"'`") if node is not None else ""


def _last_part(module: str) -> str:
    """`client` from `./api/client.js` or `example.com/api/client`."""
    name = module.rstrip("/").rpartition("/")[2]
    stem, dot, extension = name.rpartition(".")
    return stem if dot and extension in ("js", "ts", "mjs", "cjs", "jsx", "tsx") else name


# Java and C# import types, which the resolver finds by name.
_BINDING_LANGUAGES = frozenset({"typescript", "tsx", "javascript", "go"})


def _bound_names(lang: str, node, source: bytes):
    """(name, module or object) for each name an import binds."""
    if lang == "go":
        if node.type == "import_spec":
            path = _string(source, node.child_by_field_name("path"))
            alias = node.child_by_field_name("name")
            yield (_text(source, alias) if alias is not None else _last_part(path)), path
    elif node.type == "variable_declarator":
        name, value = node.child_by_field_name("name"), node.child_by_field_name("value")
        if name is None or name.type != "identifier" or value is None:
            return
        if value.type == "call_expression" and _text(source, value).startswith("require("):
            args = value.child_by_field_name("arguments")
            if args is not None and args.named_child_count == 1:
                yield _text(source, name), _last_part(_string(source, args.named_children[0]))
    elif node.type == "import_statement":
        module = _last_part(_string(source, node.child_by_field_name("source")))
        clause = next((c for c in node.named_children if c.type == "import_clause"), None)
        for part in clause.named_children if clause is not None else ():
            if part.type == "identifier":
                yield _text(source, part), module
            elif part.type == "namespace_import" and part.named_child_count:
                yield _text(source, part.named_children[0]), module
            elif part.type == "named_imports":
                for spec in part.named_children:
                    name = spec.child_by_field_name("name")
                    alias = spec.child_by_field_name("alias")
                    if name is not None:
                        bound = alias if alias is not None else name
                        yield _text(source, bound), _text(source, name)


def call_receiver(lang: str, node, source: bytes, depth: int = 0) -> str | None:
    """The receiver form of a call node, or None.

    `self`, `this` and `cls` give None: the caller keeps them as the
    `receiver` key. A receiver that is itself a call gives the form of
    that call, `f()` or `x.f()`. One that is no form below gives "?".
    """
    if lang == "csharp":
        callee, obj = node.child_by_field_name("function"), None
        if callee is not None and callee.type == "member_access_expression":
            obj = callee.child_by_field_name("expression")
        elif callee is not None and callee.type == "conditional_access_expression":
            # `repo?.Find()`. In `a?.b.Find()` the receiver is a chain.
            if callee.named_children[-1].type != "member_binding_expression":
                return "?"
            obj = callee.child_by_field_name("condition")
    elif lang == "go":
        callee = node.child_by_field_name("function")
        obj = callee.child_by_field_name("operand") if callee is not None else None
        if callee is not None and callee.type == "selector_expression" and obj is not None:
            if obj.type == "selector_expression":
                head = obj.child_by_field_name("operand")
                member = obj.child_by_field_name("field")
                if head is not None and head.type == "identifier" and member is not None:
                    return f"{_text(source, head)}.{_text(source, member)}"
                return "?"
    elif lang == "java":
        obj = node.child_by_field_name("object")
    else:
        callee = node.child_by_field_name("function")
        obj = None
        if callee is not None and callee.type == "member_expression":
            obj = callee.child_by_field_name("object")
    if obj is None:
        return None
    return _receiver_form(lang, _unwrapped(obj), source, depth)


def _receiver_form(lang: str, obj, source: bytes, depth: int) -> str | None:
    kind = obj.type
    if kind == "this":
        return None
    if kind == "identifier":
        return _text(source, obj)
    if kind == "super" or (kind == "base" and lang == "csharp"):
        return "super"
    if kind in _CALL_KINDS:
        return _call_form(lang, obj, source, depth)
    if kind in ("member_expression", "field_access", "member_access_expression"):
        head = obj.child_by_field_name("object") or obj.child_by_field_name("expression")
        member = obj.child_by_field_name("property") or obj.child_by_field_name("field")
        member = member or obj.child_by_field_name("name")
        if head is not None and head.type == "this" and member is not None:
            return "." + _text(source, member)
        return "?"
    if kind in ("new_expression", "object_creation_expression", "composite_literal"):
        type_name = _new_type(source, obj)
        return f"new {type_name}" if type_name else "?"
    return "?"


def declared_types(lang: str, root, source: bytes) -> dict:
    """The types a file declares, by scope, and the Go method and
    interface facts the resolver needs.

    Returns a list per RECEIVER_KEYS, empty when the file has none. A
    type record is {"name", "type", "line_start", "line_end", "field"}.
    Its scope is the function (locals, parameters) or the class (fields)
    it sits in; module-level names get the whole file. A local with no
    known type has the type "", so it does not take the type of an outer
    name; that is kept only for names another record types. The type of
    `x = repo.find()` is the call form `repo.find()`: what that function
    is declared to return, which "returns" holds. "bound" is
    [name, module or object] for each name an import binds (in Go, the
    import path), and
    "abstract" the names of the abstract classes.
    """
    declare = _DECLARATIONS[lang]
    types: list[dict] = []
    returns: list[dict] = []
    go_package = ""
    bound: list[list[str]] = []
    abstract: list[str] = []
    go_methods: list[dict] = []
    go_interfaces: list[dict] = []
    names: dict[tuple, dict[str, str | None]] = {}
    file_scope = (1, root.end_point[0] + 1)
    # Pre-order with an explicit stack: parameters come before the body
    # that uses them, and deep trees do not hit the recursion limit.
    stack: list[tuple] = [(root, None, None)]
    while stack:
        node, fn, klass = stack.pop()
        if node.type in _FUNCTION_KINDS:
            fn = node
        elif node.type in _CLASS_KINDS:
            klass, fn = node, None
            if _is_abstract(node, source):
                abstract.append(_text(source, node.child_by_field_name("name")))
        scope_of = {
            False: _span(fn) if fn is not None else file_scope,
            True: _span(klass) if klass is not None else None,
        }
        fn_key = (fn.start_byte, fn.end_byte) if fn is not None else None
        for name, type_name, is_field in declare(node, source, names.get(fn_key, {})):
            if is_field and (type_name is None or klass is None):
                continue
            # A parameter outside a function is an interface method's
            # signature, not a name in scope.
            if fn is None and node.type in _PARAMETER_KINDS and not is_field:
                continue
            # A parameter names its function, even as a field, so that
            # `this.x = param` can read its type.
            if fn is not None and (not is_field or node.type in _PARAMETER_KINDS):
                names.setdefault(fn_key, {})[name] = type_name
            span = scope_of[is_field]
            types.append(
                {
                    "name": name,
                    "type": type_name or "",
                    "line_start": span[0],
                    "line_end": span[1],
                    "field": is_field,
                }
            )
        if lang in _BINDING_LANGUAGES:
            bound.extend([name, module] for name, module in _bound_names(lang, node, source))
        returned = _return_record(lang, node, source)
        if returned:
            returns.append(returned)
        if lang == "go":
            if node.type == "package_clause" and node.named_child_count:
                go_package = _text(source, node.named_children[0])
            _go_facts(node, source, go_methods, go_interfaces)
        for child in reversed(node.children):
            stack.append((child, fn, klass))
    return {
        "types": named_with_a_type(types),
        "returns": named_with_a_type(returns),
        "bound": bound,
        "abstract": abstract,
        "go_package": go_package,
        "go_methods": go_methods,
        "go_interfaces": go_interfaces,
    }


def named_with_a_type(records: list[dict]) -> list[dict]:
    """The records of each name that some record gives a type."""
    typed = {record["name"] for record in records if record["type"]}
    return [record for record in records if record["name"] in typed]


def _return_record(lang: str, node, source: bytes) -> dict | None:
    """{"name", "type", "line_start", "line_end"} for a node that
    defines a function, with the type it is declared to return, or ""
    for none MIMRY reads. A Go function gives its first result, and
    `Promise<T>` or `Task<T>` its T."""
    if node.type not in _FUNCTION_KINDS and node.type not in _SIGNATURE_KINDS:
        return None
    name = node.child_by_field_name("name")
    if name is None and node.parent is not None:
        # `const make = (): Engine => ...`
        name = node.parent.child_by_field_name("name")
    if name is None:
        return None
    result = node.child_by_field_name(_RETURN_FIELDS.get(lang, "return_type"))
    if result is not None and result.type == "parameter_list":
        first = result.named_children[0] if result.named_child_count else None
        result = first.child_by_field_name("type") if first is not None else None
    line_start, line_end = _span(node)
    return {
        "name": _text(source, name),
        "type": _awaited_type(source, result) or "",
        "line_start": line_start,
        "line_end": line_end,
    }


def _awaited_type(source: bytes, node) -> str | None:
    while node is not None and node.type == "type_annotation" and node.named_child_count:
        node = node.named_children[0]
    name = _type_name(source, node)
    if name not in _AWAITED or node.type not in ("generic_type", "generic_name"):
        return name
    arguments = node.named_children[-1]
    return _type_name(source, arguments.named_children[0]) if arguments.named_children else None


def _is_abstract(node, source: bytes) -> bool:
    if node.type == "abstract_class_declaration":
        return True
    # Java groups its modifiers in one node, C# has a node for each.
    return node.type == "class_declaration" and any(
        child.type in ("modifiers", "modifier") and "abstract" in _text(source, child).split()
        for child in node.children
    )


def _span(node) -> tuple[int, int]:
    return node.start_point[0] + 1, node.end_point[0] + 1


def _go_facts(node, source: bytes, go_methods: list, go_interfaces: list) -> None:
    if node.type == "method_declaration":
        receiver = node.child_by_field_name("receiver")
        name = node.child_by_field_name("name")
        if receiver is None or name is None:
            return
        for param in receiver.named_children:
            type_name = _type_name(source, param.child_by_field_name("type"))
            if type_name:
                go_methods.append(
                    {
                        "type": type_name,
                        "name": _text(source, name),
                        "line_start": node.start_point[0] + 1,
                    }
                )
    elif node.type == "type_spec":
        body = node.child_by_field_name("type")
        if body is not None and body.type == "interface_type":
            methods = [
                _text(source, m.child_by_field_name("name"))
                for m in body.named_children
                if m.type == "method_elem" and m.child_by_field_name("name") is not None
            ]
            name = node.child_by_field_name("name")
            if name is not None:
                go_interfaces.append(
                    {
                        "name": _text(source, name),
                        "methods": sorted(set(methods)),
                        "line_start": node.start_point[0] + 1,
                        "line_end": node.end_point[0] + 1,
                    }
                )
