"""Pairs each HTTP request with the route that answers it (#696).

A link is made only when one route fits best. See http_routes for the
facts.
"""

from __future__ import annotations

import posixpath
import re

from ..intent import is_test_file
from .http_routes import VERBS, route_fact, route_parts
from .resolve import _enclosing_symbol_of

_MAX_EXTRA = 4
# A prefix any API may be served under.
_API_PREFIX = re.compile(r"api|rest|v\d+")
_WORDS = re.compile(r"[A-Z]?[a-z0-9]+|[A-Z]+")
_NEXT_API = re.compile(r"(?:^|/)(?:app/(?P<app>.*)/route|pages/(?P<pages>api/.*))\.[jt]sx?$")


def next_routes(rel_path: str, symbols: list[dict]) -> list[dict]:
    """The API routes a Next.js file declares by where it sits."""
    match = _NEXT_API.search(rel_path)
    if match is None:
        return []
    if match["pages"] is not None:
        path = re.sub(r"/index$", "", match["pages"])
        return [route_fact("", path, 1)]
    # (group) and @slot folders are not part of the URL.
    path = "/".join(p for p in match["app"].split("/") if not p.startswith(("(", "@")))
    return [
        route_fact(s["name"], path, s.get("line_start") or 1, s["name"])
        for s in symbols
        if s["name"].lower() in VERBS and s["name"].isupper()
    ]


def resolve_requests(
    http: dict[str, list[dict]],
    symbols_by_file: dict[str, list[dict]],
    import_edges: list[dict],
    bound: dict[str, list],
) -> list[dict]:
    """Links from each request to the one route that fits it best.

    A link is {"source_file", "source_id", "target_file", "target_id"};
    an id is None when no symbol holds that end.
    """
    imported: dict[str, set[str]] = {}
    for edge in import_edges:
        imported.setdefault(edge["importer"], set()).add(edge["target"])
    prefixes = _prefixes(http, imported, bound)
    index: dict[tuple[str, int], list[tuple]] = {}
    for path in sorted(set(http) | {p for p in symbols_by_file if _NEXT_API.search(p)}):
        routes = [fact for fact in http.get(path, []) if fact["role"] == "route"]
        for route in routes + next_routes(path, symbols_by_file.get(path, [])):
            for prefix in prefixes.get((path, route["on"])) or prefixes.get((path, "")) or [""]:
                parts = route_parts(f"{prefix}/{route['path']}")
                key = _index_key(parts) if parts else None
                if key is not None:
                    index.setdefault(key, []).append((path, route, parts))
    if not index:
        return []
    enclosing: dict = {}

    def symbol_at(path: str, line: int) -> dict | None:
        if path not in enclosing:
            enclosing[path] = _enclosing_symbol_of(symbols_by_file.get(path, []))
        return enclosing[path](line)

    links = []
    for path in sorted(http):
        for request in http[path]:
            if request["role"] != "request":
                continue
            found = _best_match(path, request, index)
            if found is None:
                continue
            target_file, route = found
            target_file, target = _handler(
                target_file, route, symbols_by_file, imported, symbol_at
            )
            source = symbol_at(path, request["line"])
            if target_file == path and (source is None or target is None or source is target):
                continue
            links.append(
                {
                    "source_file": path,
                    "source_id": source.get("symbol_id") if source else None,
                    "target_file": target_file,
                    "target_id": target.get("symbol_id") if target else None,
                }
            )
    return links


def _index_key(parts: list[str]) -> tuple[str, int] | None:
    """The last fixed segment and how many parameters follow it."""
    for after, part in enumerate(reversed(parts)):
        if part != "{}":
            return part, after
    return None


def _best_match(path: str, request: dict, index: dict) -> tuple[str, dict] | None:
    wanted = [part for part in request["path"].split("/") if part]
    # Python code outside a test is a server itself, so a base it does
    # not spell out is often another service: one word is not enough.
    needed = 2 if path.endswith(".py") and not is_test_file(path) else 1
    scored = []
    for after in range(len(wanted)):
        for route_file, route, parts in index.get((wanted[-1 - after], after), ()):
            if request["method"] not in ("", "*") and route["method"] not in (
                "",
                request["method"],
            ):
                continue
            # A server set up in a test answers only that test.
            if route_file != path and is_test_file(route_file):
                continue
            fixed = _fit(wanted, parts, route_file)
            if fixed >= needed:
                score = (route_file == path, fixed, -abs(len(wanted) - len(parts)))
                scored.append((score, route_file, route))
    if not scored:
        return None
    best = max(score for score, _, _ in scored)
    if not request["method"]:
        # No method given: a GET, when the path answers one.
        gets = [row for row in scored if row[0] == best and row[2]["method"] == "GET"]
        scored = gets or scored
    top = {
        (route_file, route["line"], route["handler"]): (route_file, route)
        for score, route_file, route in scored
        if score == best
    }
    return next(iter(top.values())) if len(top) == 1 else None


def _fit(wanted: list[str], parts: list[str], route_file: str) -> int:
    """How many fixed segments a request and a route share, or 0 when
    they do not fit. They are compared from the end: either side may
    lack the prefix it is served under, such as `/api/v1`.

    A route whose prefix was not found takes only a request for its own
    subject: `/notes/{}/chats` fits `/{id}/chats` in notes.py, and
    `/analytics/{}/chats` does not. For the same reason a route that
    starts with a parameter does not take a word there: `/chats/tags` is
    not `/{id}/tags`."""
    shared = min(len(wanted), len(parts))
    asked = wanted[: len(wanted) - shared]
    served = parts[: len(parts) - shared]
    if len(asked) + len(served) > _MAX_EXTRA or "{}" in asked + served:
        return 0
    if named := [part for part in asked if not _API_PREFIX.fullmatch(part)]:
        subject = {word.lower().rstrip("s") for word in _WORDS.findall(route_file)}
        if not all(
            word.lower().rstrip("s") in subject for part in named for word in _WORDS.findall(part)
        ):
            return 0
    fixed = 0
    ends = wanted[len(wanted) - shared :], parts[len(parts) - shared :]
    if not served and parts[0] == "{}" and ends[0][0] != "{}":
        return 0
    for want, part in zip(*ends, strict=True):
        if part == "{}":
            continue
        if want != part:
            return 0
        fixed += 1
    # One shared word, such as `search`, is not enough across a prefix.
    if fixed < 2 and not all(_API_PREFIX.fullmatch(part) for part in served):
        return 0
    return fixed


def _handler(path, route, symbols_by_file, imported, symbol_at) -> tuple[str, dict | None]:
    """The file and symbol that answer a route: the handler it names, in
    its own file or in one it imports, else what declares the route."""
    name = route["handler"]
    if name:
        for where in ([path], sorted(imported.get(path, ()))):
            named = [
                (file, symbol)
                for file in where
                for symbol in symbols_by_file.get(file, [])
                if symbol["name"] == name and symbol.get("kind") in ("function", "method")
            ]
            here = [pair for pair in named if pair[1].get("line_start") == route["line"]]
            if len(here or named) == 1:
                return (here or named)[0]
    return path, symbol_at(path, route["line"])


def _prefixes(http, imported, bound) -> dict[tuple[str, str], list[str]]:
    """(file, router name) -> the prefixes it is mounted under. The name
    "" stands for every router of a file mounted from another."""
    routers = {
        path: {fact["on"] for fact in facts if fact["role"] == "route"}
        for path, facts in http.items()
    }
    own: dict[tuple[str, str], list[str]] = {}
    outer: dict[str, list[str]] = {}
    for path in sorted(http):
        names = dict(tuple(pair) for pair in bound.get(path, []))
        for fact in http[path]:
            if fact["role"] != "mount":
                continue
            name = fact["name"]
            if name in routers[path] and name not in names:
                own.setdefault((path, name), []).append(fact["path"])
                continue
            module = names.get(name, name)
            targets = [
                target
                for target in sorted(imported.get(path, ()))
                if routers.get(target)
                and (_stem(target) in (module, name) or module in routers[target])
            ]
            if len(targets) == 1:
                outer.setdefault(targets[0], []).append(fact["path"])
    prefixes = {}
    for target, mounts in outer.items():
        prefixes[(target, "")] = mounts
        for name in routers[target]:
            inner = own.get((target, name), [""])
            prefixes[(target, name)] = [f"{mount}/{i}" for mount in mounts for i in inner]
    return {**own, **prefixes}


def _stem(path: str) -> str:
    """The module name of a file; a package is named by its folder."""
    stem = posixpath.basename(path).partition(".")[0]
    return posixpath.basename(posixpath.dirname(path)) if stem in ("index", "__init__") else stem
