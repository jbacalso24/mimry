"""Links from an HTTP request to the route that answers it (#696).

Each file gives a flat list of facts, kept in its references as "http":

* ``route``: a handler for a method and path,
* ``request``: a call that sends one, with a path read from a literal,
* ``mount``: a prefix a router or a routes file is served under.

A URL whose fixed part cannot be read gives no fact at all. route_links
pairs the requests with the routes.
"""

from __future__ import annotations

import ast
import posixpath
import re

HTTP_LANGUAGES = frozenset({"typescript", "tsx", "javascript", "csharp", "java"})
VERBS = frozenset({"get", "post", "put", "patch", "delete", "head", "options"})
# Stands for the part of a URL only known at run time.
_DYNAMIC = "\0"
_LOCAL_HOST = re.compile(
    r"https?://(?:localhost|127\.0\.0\.1|0\.0\.0\.0|testserver|\0+)(?::[^/]*)?"
)
# Functions that send a request, by name: fetch, apiFetch, useSWR.
_SENDER = re.compile(r"(?i)fetch|request|axios|swr|ajax")
_ROUTER = re.compile(r"(?i)(?:app|router|routes?|server|fastify|hono)$")
_JQUERY = frozenset({"$", "jQuery"})
_CSHARP_SENDER = re.compile(r"(Get|Post|Put|Patch|Delete)[A-Za-z]*Async")
_CSHARP_MAP = re.compile(r"Map(Get|Post|Put|Patch|Delete)")
_JAVA_SENDER = re.compile(r"(get|post|put|patch|delete)(?:For(?:Object|Entity|Location))?")
_ANNOTATION = re.compile(r"(?:Http)?(Get|Post|Put|Patch|Delete)(?:Mapping)?")
_JS_FUNCTIONS = frozenset({"arrow_function", "function_expression", "function"})
_JS_NAMES = frozenset({"identifier", "member_expression"})
_PARAMETER = re.compile(r"[{<\[:]")
_CATCH_ALL = re.compile(r"\*|\.\.\.|:path[}>]?$|<path:")
_MAX_PATH = 300
_MAX_PARTS = 8


def route_fact(method: str, path: str, line: int, handler: str = "", on: str = "") -> dict:
    return {
        "role": "route",
        "method": method.upper(),
        "path": path[:_MAX_PATH],
        "line": line,
        "handler": handler,
        "on": on,
    }


def _request(method: str, url: str | None, line: int, *, relative: bool = False) -> list[dict]:
    path = _request_path(url, relative) if url else None
    if path is None:
        return []
    return [{"role": "request", "method": method.upper(), "path": path, "line": line}]


def _mount(name: str, path: str | None) -> list[dict]:
    if not name or not path or _DYNAMIC in path or len(path) > _MAX_PATH:
        return []
    return [{"role": "mount", "name": name, "path": path}]


def _request_path(url: str, relative: bool) -> str | None:
    """The path of a URL with ``{}`` for each part known at run time, or
    None when it goes to another host or has no fixed part."""
    url = re.split(r"[?#]", url, maxsplit=1)[0]
    if len(url) > _MAX_PATH:
        return None
    local = _LOCAL_HOST.match(url)
    if local:
        url = url[local.end() :]
    elif "://" in url:
        return None
    else:
        # `${API_URL}/orders`: the base is unknown, the rest is a path.
        rest = url.lstrip(_DYNAMIC)
        if rest.startswith("/") or rest == url:
            url = rest
        else:
            return None
    if not url.startswith("/") and not (relative and "/" in url):
        return None
    segments = [part for part in url.split("/") if part]
    if segments and segments[-1].rstrip(_DYNAMIC):
        # `/orders${query}`: what follows the last word is a query.
        segments[-1] = segments[-1].rstrip(_DYNAMIC)
    parts = ["{}" if _DYNAMIC in part else part.casefold() for part in segments]
    if all(part == "{}" for part in parts):
        return None
    return "/" + "/".join(parts)


def route_parts(path: str) -> list[str] | None:
    """The segments of a declared path, ``{}`` for a parameter, or None
    for a catch-all, which would match anything."""
    parts = []
    for part in path.split("/"):
        if not part:
            continue
        if _CATCH_ALL.search(part) and not part.startswith(":"):
            return None
        if _PARAMETER.search(part):
            parts.append("{}")
        elif "*" in part or "(" in part:
            return None
        else:
            parts.append(part.casefold())
    return parts


# --- Python ----------------------------------------------------------


def python_http(node: ast.AST, decorators: set[int]) -> list[dict]:
    """The facts of one node of a Python tree. ``decorators`` collects
    the decorator calls, which declare a route and do not send one."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        facts = []
        for decorator in node.decorator_list:
            decorators.add(id(decorator))
            facts += _python_routes(decorator, node)
        return facts
    if not isinstance(node, ast.Call) or id(node) in decorators:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            return _python_router(node)
        return []
    if not isinstance(node.func, ast.Attribute):
        return []
    name = node.func.attr
    keywords = {k.arg: k.value for k in node.keywords if k.arg}
    if name in ("include_router", "register_blueprint"):
        prefix = keywords.get("prefix") or keywords.get("url_prefix")
        if not node.args or prefix is None:
            return []
        router = node.args[0]
        base = router.value if isinstance(router, ast.Attribute) else router
        return _mount(getattr(base, "id", None) or getattr(base, "attr", ""), _python_url(prefix))
    args = node.args
    method = name
    if name == "request" and len(args) > 1:
        verb = _python_url(args[0]) or ""
        method, args = (verb if verb.lower() in VERBS else ""), args[1:]
    elif name not in VERBS:
        return []
    url = args[0] if args else keywords.get("url")
    return _request(method, _python_url(url), node.lineno)


def _python_routes(decorator: ast.expr, function) -> list[dict]:
    if not isinstance(decorator, ast.Call) or not isinstance(decorator.func, ast.Attribute):
        return []
    name = decorator.func.attr
    if name not in VERBS and name not in ("route", "api_route"):
        return []
    keywords = {k.arg: k.value for k in decorator.keywords if k.arg}
    path = decorator.args[0] if decorator.args else keywords.get("path")
    if not isinstance(path, ast.Constant) or not isinstance(path.value, str):
        return []
    owner = decorator.func.value
    on = getattr(owner, "id", None) or getattr(owner, "attr", "")
    methods = [name]
    if name not in VERBS:
        listed = keywords.get("methods")
        # Flask answers GET when no method is named.
        methods = ["get"]
        if isinstance(listed, (ast.List, ast.Tuple, ast.Set)):
            methods = [m.value for m in listed.elts if isinstance(getattr(m, "value", 0), str)]
    return [route_fact(m, path.value, function.lineno, function.name, on) for m in methods]


def _python_router(node: ast.Assign) -> list[dict]:
    """`router = APIRouter(prefix="/orders")`, a prefix of its own."""
    prefix = next(
        (k.value for k in node.value.keywords if k.arg in ("prefix", "url_prefix")), None
    )
    target = node.targets[0]
    if prefix is None or not isinstance(target, ast.Name):
        return []
    return _mount(target.id, _python_url(prefix))


def _python_url(node: ast.AST | None, depth: int = 0) -> str | None:
    if node is None:
        return None
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else _DYNAMIC
    if isinstance(node, ast.JoinedStr):
        return "".join(
            str(part.value) if isinstance(part, ast.Constant) else _DYNAMIC for part in node.values
        )
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add) and depth < _MAX_PARTS:
        left, right = _python_url(node.left, depth + 1), _python_url(node.right, depth + 1)
        return f"{left}{right}"
    return _DYNAMIC


# --- JavaScript, TypeScript, C# and Java -----------------------------


def _text(source: bytes, node) -> str:
    return (
        "" if node is None else source[node.start_byte : node.end_byte].decode("utf-8", "replace")
    )


def _url(source: bytes, node, depth: int = 0) -> str:
    """The text of a string expression, with a mark for each part that
    is not a literal."""
    if node is None:
        return ""
    kind = node.type
    if kind in ("string", "string_literal", "template_string", "interpolated_string_expression"):
        text = []
        for child in node.named_children:
            if child.type in ("string_fragment", "string_literal_content", "string_content"):
                text.append(_text(source, child))
            elif child.type != "interpolation_start":
                text.append(_DYNAMIC)
        return "".join(text)
    if kind == "verbatim_string_literal":
        return _text(source, node)[2:-1]
    if kind == "binary_expression" and depth < _MAX_PARTS:
        left = _url(source, node.child_by_field_name("left"), depth + 1)
        return left + _url(source, node.child_by_field_name("right"), depth + 1)
    if kind in ("argument", "parenthesized_expression") and node.named_child_count:
        return _url(source, node.named_children[-1], depth + 1) if depth < _MAX_PARTS else _DYNAMIC
    return _DYNAMIC


def call_http(lang: str, node, source: bytes, name: str) -> list[dict]:
    """The facts of one call of a tree-sitter language."""
    if lang not in HTTP_LANGUAGES:
        return []
    arguments = node.child_by_field_name("arguments")
    if arguments is None or arguments.type == "template_string":
        return []
    args = [child for child in arguments.named_children if child.type != "comment"]
    if not args:
        return []
    line = node.start_point[0] + 1
    if lang == "csharp":
        return _csharp_call(node, source, name, args, line)
    if lang == "java":
        sender = _JAVA_SENDER.fullmatch(name)
        if sender or name in ("exchange", "uri"):
            return _request(sender[1] if sender else "", _url(source, args[0]), line)
        return []
    return _js_call(node, source, name, args, line)


def _csharp_call(node, source: bytes, name: str, args: list, line: int) -> list[dict]:
    mapped = _CSHARP_MAP.fullmatch(name)
    if mapped or name == "MapGroup":
        path = _url(source, args[0])
        if _DYNAMIC in path:
            return []
        if name == "MapGroup":
            # `var orders = app.MapGroup("/orders");`
            owner = node.parent
            return (
                _mount(_text(source, owner.child_by_field_name("name")), path)
                if owner is not None and owner.type == "variable_declarator"
                else []
            )
        function = node.child_by_field_name("function")
        on = _text(source, function.child_by_field_name("expression")) if function else ""
        handler = args[-1].named_children[-1] if args[-1].named_child_count else None
        named = handler is not None and handler.type in ("identifier", "member_access_expression")
        target = _text(source, handler).rpartition(".")[2] if named else ""
        return [route_fact(mapped[1], path, line, target, on)]
    sender = _CSHARP_SENDER.fullmatch(name)
    return _request(sender[1], _url(source, args[0]), line, relative=True) if sender else []


def _js_receiver(source: bytes, node) -> str:
    """The last name of what a call is made on: `app` for `this.app`,
    `request` for `request(app)`."""
    function = node.child_by_field_name("function")
    if function is None or function.type != "member_expression":
        return ""
    owner = function.child_by_field_name("object")
    if owner is not None and owner.type == "call_expression":
        owner = owner.child_by_field_name("function")
    if owner is not None and owner.type == "member_expression":
        owner = owner.child_by_field_name("property")
    return _text(source, owner) if owner is not None else ""


def _js_pairs(source: bytes, node) -> dict:
    """Key -> value node of an object literal."""
    if node is None or node.type != "object":
        return {}
    return {
        _text(source, pair.child_by_field_name("key")): pair.child_by_field_name("value")
        for pair in node.named_children
        if pair.type == "pair"
    }


def _js_call(node, source: bytes, name: str, args: list, line: int) -> list[dict]:
    receiver = _js_receiver(source, node)
    verb = name.lower() if receiver and name.lower() in VERBS else ""
    first, last = args[0], args[-1]
    if receiver and name in ("use", "route") and len(args) > 1 and _ROUTER.search(receiver):
        path = _url(source, first)
        return _mount(_js_router(source, last), path) if path.startswith("/") else []
    if verb and _ROUTER.search(receiver) and last.type in _JS_FUNCTIONS | _JS_NAMES:
        path = _js_chained_path(source, node) if first is last else _url(source, first)
        if not path or _DYNAMIC in path or not path.startswith("/"):
            return []
        handler = _text(source, last).rpartition(".")[2] if last.type in _JS_NAMES else ""
        return [route_fact(verb, path, line, handler, receiver)]
    # A mock server's `http.get("/x", () => ...)` sends nothing.
    if verb and last.type in _JS_FUNCTIONS and receiver not in _JQUERY:
        return []
    if not verb and not _SENDER.search(name):
        return []
    options: dict = {}
    for arg in args[:3]:
        options.update(_js_pairs(source, arg))
    url = options["url"] if first.type not in _URL_KINDS and "url" in options else first
    method = verb
    if not method:
        given = options.get("method", options.get("type"))
        if given is not None:
            method = _url(source, given)
            # Only known at run time: any method, never assumed.
            method = method if method.lower() in VERBS else "*"
        elif name == "fetch" and (len(args) == 1 or last.type == "object"):
            method = "get"
    return _request(method, _url(source, url), line)


_URL_KINDS = frozenset({"string", "template_string", "binary_expression"})


def _js_router(source: bytes, node) -> str:
    """The router a mount names: `orders`, or the file of a require."""
    if node.type == "identifier":
        return _text(source, node)
    if node.type == "member_expression":
        return _text(source, node.child_by_field_name("object"))
    if node.type == "call_expression" and _text(source, node).startswith("require("):
        arguments = node.child_by_field_name("arguments")
        if arguments is not None and arguments.named_child_count:
            return posixpath.basename(_url(source, arguments.named_children[0]))
    return ""


def _js_chained_path(source: bytes, node) -> str:
    """The path of `router.route("/x").get(show).post(create)`."""
    for _ in range(_MAX_PARTS):
        function = node.child_by_field_name("function")
        if function is None or function.type != "member_expression":
            return ""
        node = function.child_by_field_name("object")
        if node is None or node.type != "call_expression":
            return ""
        called = node.child_by_field_name("function")
        if called is not None and _text(source, called).endswith(".route"):
            arguments = node.child_by_field_name("arguments")
            named = arguments.named_children if arguments is not None else []
            return _url(source, named[0]) if named else ""
    return ""


def annotated_routes(lang: str, node, source: bytes, name: str) -> list[dict]:
    """The routes a C# or Java method declares in its attributes or
    annotations, under the prefix its class declares."""
    if lang not in ("csharp", "java") or node.type != "method_declaration":
        return []
    own = [mark for mark in _marks(lang, node, source) if _verb_of(mark) is not None]
    if not own:
        return []
    owner = node.parent
    while owner is not None and owner.type not in ("class_declaration", "record_declaration"):
        owner = owner.parent
    prefixes = [""]
    if owner is not None:
        marks = _marks(lang, owner, source)
        prefixes = [path for kind, path, _ in marks if kind in ("Route", "RequestMapping")] or [""]
        controller = re.sub(r"Controller$", "", _text(source, owner.child_by_field_name("name")))
        prefixes = [re.sub(r"(?i)\[controller\]", controller, path) for path in prefixes]
    identifier = node.child_by_field_name("name")
    line = identifier.start_point[0] + 1
    # A second attribute may hold the path: [HttpGet] [Route("x")].
    extra = next((path for kind, path, _ in _marks(lang, node, source) if kind == "Route"), "")
    routes = []
    for mark in own:
        path = re.sub(r"(?i)\[action\]", name, mark[1] or extra)
        for prefix in prefixes:
            absolute = lang == "csharp" and path.startswith(("/", "~/"))
            full = path.lstrip("~") if absolute else f"{prefix}/{path}"
            if _DYNAMIC not in full:
                routes.append(route_fact(_verb_of(mark) or "", full, line, name))
    return routes


def _verb_of(mark: tuple[str, str, str]) -> str | None:
    """The method an attribute answers: "" for any, None if no route."""
    kind, _, method = mark
    verb = _ANNOTATION.fullmatch(kind)
    if verb and (kind.startswith("Http") or kind.endswith("Mapping")):
        return verb[1]
    return method if kind == "RequestMapping" else None


def _marks(lang: str, node, source: bytes) -> list[tuple[str, str, str]]:
    """(name, path, method) of each attribute or annotation."""
    if lang == "csharp":
        lists = [child for child in node.children if child.type == "attribute_list"]
    else:
        lists = [child for child in node.children if child.type == "modifiers"]
    found = []
    for group in lists:
        for mark in group.named_children:
            if mark.type not in ("attribute", "annotation", "marker_annotation"):
                continue
            name = _text(source, mark.child_by_field_name("name")).rpartition(".")[2]
            path = method = ""
            held = mark.child_by_field_name("arguments") or next(
                (c for c in mark.named_children if c.type == "attribute_argument_list"), None
            )
            for arg in held.named_children if held is not None else ():
                key, value = "value", arg
                if arg.type == "element_value_pair":
                    key = _text(source, arg.child_by_field_name("key"))
                    value = arg.child_by_field_name("value")
                elif arg.type == "attribute_argument":
                    # [HttpGet(Name = "x")] names the route, not a path.
                    if arg.child_by_field_name("name") is not None or arg.named_child_count != 1:
                        continue
                    value = arg.named_children[0]
                if value.type == "element_value_array_initializer" and value.named_child_count:
                    value = value.named_children[0]
                if key in ("value", "path"):
                    path = path or _url(source, value)
                elif key == "method":
                    method = _text(source, value).rpartition(".")[2]
            found.append((name, path, method))
    return found
