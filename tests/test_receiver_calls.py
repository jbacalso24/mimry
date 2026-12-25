from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from mimry.commands import cmd_init
from mimry.indexer import write_index
from mimry.storage import load_pointer


def _index(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: dict[str, str]):
    root = tmp_path / "repo"
    for rel_path, source in files.items():
        path = root / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
    monkeypatch.setenv("MIMRY_CACHE_HOME", str(tmp_path / "cache"))
    assert cmd_init(SimpleNamespace(root=root, root_type="repo", skip_graph=True)) == 0
    pointer = load_pointer(root)
    assert pointer is not None
    write_index(root, pointer)
    index = Path(load_pointer(root)["indexPath"])
    return json.loads((index / "graph.json").read_text(encoding="utf-8"))


def _calls(graph: dict, caller: str) -> set[tuple[str, str, str, str]]:
    """(file, name, confidence, resolved_by) of what ``caller`` calls.

    The caller is matched by name, in any file."""
    nodes = {n["id"]: n for n in graph["nodes"] if n.get("type") == "symbol"}
    caller_ids = {node_id for node_id, n in nodes.items() if n.get("label") == caller}
    # Constructor calls land on the class; the receiver rules are about
    # the callables.
    found = set()
    for edge in graph["edges"]:
        if edge.get("relation") != "calls" or edge["source"] not in caller_ids:
            continue
        target = nodes.get(edge["target"])
        if target is None or target.get("kind") not in ("function", "method"):
            continue
        found.add(
            (
                target.get("source_file", ""),
                target.get("label", ""),
                edge["confidence"],
                edge.get("resolved_by"),
            )
        )
    return found


def _names(calls: set[tuple[str, str, str, str]]) -> set[tuple[str, str]]:
    return {(path, name) for path, name, _, _ in calls}


# Python ---------------------------------------------------------------

PY_REPO = """class BaseRepo:
    def save(self, key):
        return key


class OrderRepo(BaseRepo):
    def find(self, key):
        return key
"""

PY_CACHE = """class Cache:
    def find(self, key):
        return None
"""


def test_python_typed_field_reaches_the_field_type_only(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "app/__init__.py": "",
            "app/repo.py": PY_REPO,
            "app/cache.py": PY_CACHE,
            "app/service.py": (
                "from .cache import Cache\n"
                "from .repo import OrderRepo\n"
                "\n\n"
                "class Service:\n"
                "    def __init__(self, repo: OrderRepo):\n"
                "        self.repo = repo\n"
                "        self.cache = Cache()\n"
                "\n"
                "    def load(self, key):\n"
                "        return self.repo.find(key)\n"
                "\n"
                "    def peek(self, key):\n"
                "        return self.cache.find(key)\n"
            ),
        },
    )
    assert _calls(graph, "load") == {("app/repo.py", "find", "EXTRACTED", "type")}
    assert _calls(graph, "peek") == {("app/cache.py", "find", "EXTRACTED", "type")}


def test_python_typed_param_and_local_from_constructor(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "app/__init__.py": "",
            "app/repo.py": PY_REPO,
            "app/main.py": (
                "from .repo import OrderRepo\n"
                "\n\n"
                "def by_param(repo: OrderRepo, key):\n"
                "    return repo.find(key)\n"
                "\n\n"
                "def by_local(key):\n"
                "    repo = OrderRepo()\n"
                "    return repo.find(key)\n"
            ),
        },
    )
    expected = {("app/repo.py", "find", "EXTRACTED", "type")}
    assert _calls(graph, "by_param") == expected
    assert _calls(graph, "by_local") == expected


def test_python_method_on_a_base_class_in_another_file(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "app/__init__.py": "",
            "app/repo.py": PY_REPO,
            "app/run.py": (
                "from .repo import OrderRepo\n"
                "\n\n"
                "def run(key):\n"
                "    repo = OrderRepo()\n"
                "    repo.save(key)\n"
                "    return repo.find(key)\n"
            ),
        },
    )
    assert _calls(graph, "run") == {
        ("app/repo.py", "save", "EXTRACTED", "type"),
        ("app/repo.py", "find", "EXTRACTED", "type"),
    }


def test_python_known_type_with_missing_method_gives_nothing(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "app/__init__.py": "",
            "app/repo.py": PY_REPO,
            "app/main.py": (
                "from .repo import OrderRepo\n"
                "\n\n"
                "def missing(key):\n"
                "    return key\n"
                "\n\n"
                "def go(key):\n"
                "    repo = OrderRepo()\n"
                "    return repo.missing(key)\n"
            ),
        },
    )
    assert _calls(graph, "go") == set()


def test_python_unknown_receiver_never_reaches_a_module_function(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "app/__init__.py": "",
            "app/service.py": (
                "def find(key):\n"
                "    return key\n"
                "\n\n"
                "def load(thing, key):\n"
                "    return thing.find(key)\n"
            ),
        },
    )
    assert _calls(graph, "load") == set()


def test_python_same_name_in_two_types_picks_the_right_one(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "app/__init__.py": "",
            "app/repo.py": PY_REPO,
            "app/cache.py": PY_CACHE,
            "app/main.py": (
                "from .cache import Cache\n"
                "from .repo import OrderRepo\n"
                "\n\n"
                "def go(key):\n"
                "    a = OrderRepo()\n"
                "    b = Cache()\n"
                "    return a.find(key), b.find(key)\n"
            ),
        },
    )
    assert _names(_calls(graph, "go")) == {("app/repo.py", "find"), ("app/cache.py", "find")}


def test_python_name_only_is_marked_as_such(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "app/__init__.py": "",
            "app/pool.py": ("class Pool:\n    def drain(self):\n        return 1\n"),
            "app/main.py": (
                "from .pool import Pool\n\n\ndef go(thing):\n    return thing.drain()\n"
            ),
        },
    )
    assert _calls(graph, "go") == {("app/pool.py", "drain", "INFERRED", "name")}


def test_python_re_export_through_two_init_files(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "app/__init__.py": "from .core import OrderRepo\n",
            "app/core/__init__.py": "from .repo import OrderRepo\n",
            "app/core/repo.py": PY_REPO,
            "main.py": (
                "from app import OrderRepo\n"
                "\n\n"
                "def go(key):\n"
                "    repo = OrderRepo()\n"
                "    return repo.find(key)\n"
            ),
        },
    )
    assert _calls(graph, "go") == {
        ("app/core/repo.py", "find", "INFERRED", "type"),
    }


def test_python_conflicting_types_in_one_scope_decline(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "app/__init__.py": "",
            "app/repo.py": PY_REPO,
            "app/cache.py": PY_CACHE,
            "app/main.py": (
                "from .cache import Cache\n"
                "from .repo import OrderRepo\n"
                "\n\n"
                "def go(a: OrderRepo, key):\n"
                "    a = Cache()\n"
                "    return a.find(key)\n"
            ),
        },
    )
    assert _calls(graph, "go") == set()


def test_python_inheritance_cycle_terminates(tmp_path, monkeypatch):
    started = time.monotonic()
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "app/__init__.py": "",
            "app/loop.py": (
                "class A(B):\n"
                "    pass\n"
                "\n\n"
                "class B(A):\n"
                "    pass\n"
                "\n\n"
                "def go():\n"
                "    a = A()\n"
                "    return a.absent()\n"
            ),
        },
    )
    assert time.monotonic() - started < 60
    assert _calls(graph, "go") == set()


# TypeScript -----------------------------------------------------------

TS_REPO = """export class BaseRepo {
  save(key: string) {
    return key;
  }
}

export class OrderRepo extends BaseRepo {
  find(key: string) {
    return key;
  }
}
"""


def test_ts_typed_field_param_and_local(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "src/repo.ts": TS_REPO,
            "src/service.ts": (
                "import { OrderRepo } from './repo';\n"
                "\n"
                "export class Service {\n"
                "  private repo: OrderRepo;\n"
                "  constructor(repo: OrderRepo) {\n"
                "    this.repo = repo;\n"
                "  }\n"
                "  load(key: string) {\n"
                "    return this.repo.find(key);\n"
                "  }\n"
                "}\n"
                "\n"
                "export function byParam(repo: OrderRepo, key: string) {\n"
                "  return repo.find(key);\n"
                "}\n"
                "\n"
                "export function byLocal(key: string) {\n"
                "  const repo = new OrderRepo();\n"
                "  return repo.find(key);\n"
                "}\n"
            ),
        },
    )
    expected = {("src/repo.ts", "find", "EXTRACTED", "type")}
    assert _calls(graph, "load") == expected
    assert _calls(graph, "byParam") == expected
    assert _calls(graph, "byLocal") == expected


def test_ts_method_on_a_base_class_in_another_file(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "src/repo.ts": TS_REPO,
            "src/run.ts": (
                "import { OrderRepo } from './repo';\n"
                "\n"
                "export function run(key: string) {\n"
                "  const repo = new OrderRepo();\n"
                "  repo.save(key);\n"
                "}\n"
            ),
        },
    )
    assert _calls(graph, "run") == {("src/repo.ts", "save", "EXTRACTED", "type")}


def test_ts_interface_links_its_implementers(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "src/store.ts": (
                "export interface Store {\n"
                "  find(key: string): string;\n"
                "}\n"
                "\n"
                "export class MemStore implements Store {\n"
                "  find(key: string) {\n"
                "    return key;\n"
                "  }\n"
                "}\n"
            ),
            "src/svc.ts": (
                "import { Store } from './store';\n"
                "\n"
                "export class Svc {\n"
                "  constructor(private store: Store) {}\n"
                "  go(key: string) {\n"
                "    return this.store.find(key);\n"
                "  }\n"
                "}\n"
            ),
        },
    )
    assert ("src/store.ts", "find", "INFERRED", "type") in _calls(graph, "go")


def test_ts_known_type_with_missing_method_gives_nothing(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "src/repo.ts": TS_REPO,
            "src/run.ts": (
                "import { OrderRepo } from './repo';\n"
                "\n"
                "export function run() {\n"
                "  const repo = new OrderRepo();\n"
                "  return repo.absent();\n"
                "}\n"
            ),
        },
    )
    assert _calls(graph, "run") == set()


def test_ts_unknown_receiver_never_reaches_a_module_function(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "src/util.ts": "export function find(key: string) {\n  return key;\n}\n",
            "src/run.ts": (
                "import { find } from './util';\n"
                "\n"
                "export function run(thing: any, key: string) {\n"
                "  return thing.find(key) ?? find(key);\n"
                "}\n"
            ),
        },
    )
    assert _calls(graph, "run") == {("src/util.ts", "find", "EXTRACTED", "import")}


def test_ts_same_name_in_two_types_picks_the_right_one(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "src/repo.ts": TS_REPO,
            "src/cache.ts": (
                "export class Cache {\n  find(key: string) {\n    return key;\n  }\n}\n"
            ),
            "src/run.ts": (
                "import { OrderRepo } from './repo';\n"
                "import { Cache } from './cache';\n"
                "\n"
                "export function run(key: string) {\n"
                "  const a = new OrderRepo();\n"
                "  const b = new Cache();\n"
                "  return [a.find(key), b.find(key)];\n"
                "}\n"
            ),
        },
    )
    finds = {(path, name) for path, name, _, _ in _calls(graph, "run") if name == "find"}
    assert finds == {("src/repo.ts", "find"), ("src/cache.ts", "find")}


def test_ts_re_export_through_two_barrels(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "src/app/index.ts": "export * from './core';\n",
            "src/app/core/index.ts": "export * from './repo';\n",
            "src/app/core/repo.ts": TS_REPO,
            "src/main.ts": (
                "import { OrderRepo } from './app';\n"
                "\n"
                "export function run(key: string) {\n"
                "  const repo = new OrderRepo();\n"
                "  return repo.find(key);\n"
                "}\n"
            ),
        },
    )
    assert _calls(graph, "run") == {("src/app/core/repo.ts", "find", "INFERRED", "type")}


def test_ts_more_than_five_implementers_link_only_the_interface(tmp_path, monkeypatch):
    impl = "export class Impl{} implements Store {{\n  find(key: string) {{}}\n}}\n"
    impls = "".join(impl.format(n) for n in range(6))
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "src/store.ts": "export interface Store {\n  find(key: string): string;\n}\n" + impls,
            "src/svc.ts": (
                "import { Store } from './store';\n"
                "\n"
                "export function go(store: Store, key: string) {\n"
                "  return store.find(key);\n"
                "}\n"
            ),
        },
    )
    assert not any(name.startswith("Impl") for _, name, _, _ in _calls(graph, "go"))


def test_ts_inheritance_cycle_terminates(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "src/loop.ts": (
                "class A extends B {}\n"
                "class B extends A {}\n"
                "export function go() {\n"
                "  const a = new A();\n"
                "  return a.absent();\n"
                "}\n"
            ),
        },
    )
    assert _calls(graph, "go") == set()


# C# -------------------------------------------------------------------

CS_REPO = """public class BaseRepo {
    public void Save(string key) { }
}

public class OrderRepo : BaseRepo {
    public string Find(string key) { return key; }
}
"""


def test_csharp_typed_field_param_and_local(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "src/OrderRepo.cs": CS_REPO,
            "src/Service.cs": (
                "public class Service {\n"
                "    private OrderRepo repo;\n"
                "    public string Load(string key) { return repo.Find(key); }\n"
                "    public string ByParam(OrderRepo r, string key) { return r.Find(key); }\n"
                "    public string ByLocal(string key) {\n"
                "        var r = new OrderRepo();\n"
                "        return r.Find(key);\n"
                "    }\n"
                "}\n"
            ),
        },
    )
    expected = {("src/OrderRepo.cs", "Find", "INFERRED", "type")}
    assert _calls(graph, "Load") == expected
    assert _calls(graph, "ByParam") == expected
    assert _calls(graph, "ByLocal") == expected


def test_csharp_method_on_a_base_class_in_another_file(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "src/OrderRepo.cs": CS_REPO,
            "src/Run.cs": (
                "public class Run {\n"
                "    public void Go(string key) {\n"
                "        var r = new OrderRepo();\n"
                "        r.Save(key);\n"
                "    }\n"
                "}\n"
            ),
        },
    )
    assert _calls(graph, "Go") == {("src/OrderRepo.cs", "Save", "INFERRED", "type")}


def test_csharp_interface_links_its_implementers(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "src/Store.cs": (
                "public interface IStore {\n    string Find(string key);\n}\n"
                "public class MemStore : IStore {\n"
                "    public string Find(string key) { return key; }\n}\n"
            ),
            "src/Svc.cs": (
                "public class Svc {\n"
                "    private IStore store;\n"
                "    public string Go(string key) { return store.Find(key); }\n"
                "}\n"
            ),
        },
    )
    assert ("src/Store.cs", "Find", "INFERRED", "type") in _calls(graph, "Go")


def test_csharp_known_type_with_missing_method_gives_nothing(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "src/OrderRepo.cs": CS_REPO,
            "src/Run.cs": (
                "public class Run {\n"
                "    public void Go() {\n"
                "        var r = new OrderRepo();\n"
                "        r.Absent();\n"
                "    }\n"
                "}\n"
            ),
        },
    )
    assert _calls(graph, "Go") == set()


def test_csharp_unknown_receiver_with_no_import_reaches_nothing(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "src/Helpers.cs": (
                "public class Helpers {\n    public static int Find() { return 1; }\n}\n"
            ),
            "src/Run.cs": (
                "public class Run {\n"
                "    public int Go(dynamic thing) { return thing.Find(); }\n"
                "}\n"
            ),
        },
    )
    assert not any(path == "src/Helpers.cs" for path, *_ in _calls(graph, "Go"))


def test_csharp_same_name_in_two_types_picks_the_right_one(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "src/OrderRepo.cs": CS_REPO,
            "src/Cache.cs": (
                "public class Cache {\n    public string Find(string key) { return key; }\n}\n"
            ),
            "src/Run.cs": (
                "public class Run {\n"
                "    public string Go(string key) {\n"
                "        var a = new OrderRepo();\n"
                "        var b = new Cache();\n"
                "        return a.Find(key) + b.Find(key);\n"
                "    }\n"
                "}\n"
            ),
        },
    )
    finds = {(path, name) for path, name, _, _ in _calls(graph, "Go") if name == "Find"}
    assert finds == {("src/OrderRepo.cs", "Find"), ("src/Cache.cs", "Find")}


# Java -----------------------------------------------------------------

JAVA_REPO = """public class BaseRepo {
    public void save(String key) { }
}
"""

JAVA_ORDER = """public class OrderRepo extends BaseRepo {
    public String find(String key) { return key; }
}
"""


def test_java_typed_field_param_and_local(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "src/OrderRepo.java": JAVA_ORDER,
            "src/BaseRepo.java": JAVA_REPO,
            "src/Service.java": (
                "public class Service {\n"
                "    private OrderRepo repo;\n"
                "    public String load(String key) { return this.repo.find(key); }\n"
                "    public String byParam(OrderRepo r, String key) { return r.find(key); }\n"
                "    public String byLocal(String key) {\n"
                "        var r = new OrderRepo();\n"
                "        return r.find(key);\n"
                "    }\n"
                "}\n"
            ),
        },
    )
    expected = {("src/OrderRepo.java", "find", "INFERRED", "type")}
    assert _calls(graph, "load") == expected
    assert _calls(graph, "byParam") == expected
    assert _calls(graph, "byLocal") == expected


def test_java_method_on_a_base_class_in_another_file(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "src/OrderRepo.java": JAVA_ORDER,
            "src/BaseRepo.java": JAVA_REPO,
            "src/Run.java": (
                "public class Run {\n"
                "    public void go(String key) {\n"
                "        OrderRepo r = new OrderRepo();\n"
                "        r.save(key);\n"
                "    }\n"
                "}\n"
            ),
        },
    )
    assert _calls(graph, "go") == {("src/BaseRepo.java", "save", "INFERRED", "type")}


def test_java_interface_links_its_implementers(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "src/Store.java": (
                "public interface Store {\n    String find(String key);\n}\n"
                "class MemStore implements Store {\n"
                "    public String find(String key) { return key; }\n}\n"
            ),
            "src/Svc.java": (
                "public class Svc {\n"
                "    private Store store;\n"
                "    public String go(String key) { return store.find(key); }\n"
                "}\n"
            ),
        },
    )
    assert ("src/Store.java", "find", "INFERRED", "type") in _calls(graph, "go")


def test_java_known_type_with_missing_method_gives_nothing(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "src/OrderRepo.java": JAVA_ORDER,
            "src/BaseRepo.java": JAVA_REPO,
            "src/Run.java": (
                "public class Run {\n"
                "    public void go() {\n"
                "        OrderRepo r = new OrderRepo();\n"
                "        r.absent();\n"
                "    }\n"
                "}\n"
            ),
        },
    )
    assert _calls(graph, "go") == set()


def test_java_same_name_in_two_types_picks_the_right_one(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "src/OrderRepo.java": JAVA_ORDER,
            "src/BaseRepo.java": JAVA_REPO,
            "src/Cache.java": (
                "public class Cache {\n    public String find(String key) { return key; }\n}\n"
            ),
            "src/Run.java": (
                "public class Run {\n"
                "    public String go(String key) {\n"
                "        OrderRepo a = new OrderRepo();\n"
                "        Cache b = new Cache();\n"
                "        return a.find(key) + b.find(key);\n"
                "    }\n"
                "}\n"
            ),
        },
    )
    finds = {(path, name) for path, name, _, _ in _calls(graph, "go") if name == "find"}
    assert finds == {("src/OrderRepo.java", "find"), ("src/Cache.java", "find")}


# Go -------------------------------------------------------------------

GO_REPO = """package app

type Repo struct {
	name string
}

func (r *Repo) Find(key string) string {
	return key
}
"""

GO_BASE = """package app

func (r *Repo) Save(key string) {
}
"""


def test_go_typed_field_param_and_local(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "app/repo.go": GO_REPO,
            "app/service.go": (
                "package app\n"
                "\n"
                "type Service struct {\n"
                "\trepo *Repo\n"
                "}\n"
                "\n"
                "func (s *Service) Load(key string) string {\n"
                "\treturn s.repo.Find(key)\n"
                "}\n"
                "\n"
                "func ByParam(r *Repo, key string) string {\n"
                "\treturn r.Find(key)\n"
                "}\n"
                "\n"
                "func ByLocal(key string) string {\n"
                "\tr := &Repo{}\n"
                "\treturn r.Find(key)\n"
                "}\n"
            ),
        },
    )
    # A type of the caller's own package is certain.
    expected = {("app/repo.go", "Find", "EXTRACTED", "type")}
    assert _calls(graph, "Load") == expected
    assert _calls(graph, "ByParam") == expected
    assert _calls(graph, "ByLocal") == expected


def test_go_method_declared_in_another_file_of_the_package(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "app/repo.go": GO_REPO,
            "app/base.go": GO_BASE,
            "app/run.go": (
                "package app\n\nfunc Run(key string) {\n\tr := &Repo{}\n\tr.Save(key)\n}\n"
            ),
        },
    )
    assert _calls(graph, "Run") == {("app/base.go", "Save", "EXTRACTED", "type")}


def test_go_interface_links_its_implementers(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "app/store.go": (
                "package app\n"
                "\n"
                "type Store interface {\n"
                "\tFind(key string) string\n"
                "}\n"
                "\n"
                "type Mem struct{}\n"
                "\n"
                "func (m Mem) Find(key string) string {\n"
                "\treturn key\n"
                "}\n"
            ),
            "app/use.go": (
                "package app\n\nfunc Use(s Store, key string) string {\n\treturn s.Find(key)\n}\n"
            ),
        },
    )
    assert ("app/store.go", "Find", "INFERRED", "type") in _calls(graph, "Use")


def test_go_known_type_with_missing_method_gives_nothing(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "app/repo.go": GO_REPO,
            "app/run.go": ("package app\n\nfunc Run() {\n\tr := &Repo{}\n\tr.Absent()\n}\n"),
        },
    )
    assert _calls(graph, "Run") == set()


def test_go_unknown_receiver_never_reaches_a_free_function(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "app/util.go": "package app\n\nfunc Find(key string) string {\n\treturn key\n}\n",
            "app/run.go": (
                "package app\n\nfunc Run(thing interface{}, key string) string {\n"
                "\treturn thing.Find(key)\n}\n"
            ),
        },
    )
    assert _calls(graph, "Run") == set()


def test_go_same_name_in_two_types_picks_the_right_one(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "app/repo.go": GO_REPO,
            "app/cache.go": (
                "package app\n\ntype Cache struct{}\n\n"
                "func (c *Cache) Find(key string) string {\n\treturn key\n}\n"
            ),
            "app/run.go": (
                "package app\n\nfunc Run(key string) string {\n"
                "\ta := &Repo{}\n\tb := &Cache{}\n"
                "\treturn a.Find(key) + b.Find(key)\n}\n"
            ),
        },
    )
    finds = {(path, name) for path, name, _, _ in _calls(graph, "Run") if name == "Find"}
    assert finds == {("app/repo.go", "Find"), ("app/cache.go", "Find")}


# Output ---------------------------------------------------------------


def _graph(nodes: list[dict], edges: list[tuple[str, str, str, str]]) -> dict:
    return {
        "nodes": nodes,
        "edges": [
            {
                "source": source,
                "target": target,
                "relation": "calls",
                "confidence": confidence,
                "resolved_by": by,
            }
            for source, target, confidence, by in edges
        ],
    }


def _symbol(node_id: str, label: str, kind: str, path: str, line: int) -> dict:
    return {
        "id": node_id,
        "label": label,
        "kind": kind,
        "type": "symbol",
        "source_file": path,
        "line": line,
    }


def test_call_rows_carry_the_route_and_same_name_for_name_only():
    from mimry.core.artifacts import call_lookup

    graph = _graph(
        [
            _symbol("go", "go", "function", "app/main.py", 4),
            _symbol("drain", "drain", "method", "app/pool.py", 2),
            _symbol("drain2", "drain", "method", "app/other.py", 2),
        ],
        [("go", "drain", "INFERRED", "name")],
    )
    payload = call_lookup(graph, "go", "callees", 1)
    assert payload["results"] == [
        {
            "name": "drain",
            "kind": "method",
            "path": "app/pool.py",
            "line": 2,
            "depth": 1,
            "confidence": "INFERRED",
            "resolved_by": "name",
            "same_name": 1,
        }
    ]


def test_inferred_mark_says_name_only_for_a_name_match():
    from mimry.queries import inferred_mark

    assert inferred_mark("INFERRED", "name") == " (name only)"
    assert inferred_mark("INFERRED", "import") == " (inferred)"
    assert inferred_mark("INFERRED", None) == " (inferred)"
    assert inferred_mark("EXTRACTED", "type") == ""


def test_cli_repro_reports_typed_targets_and_name_only(tmp_path, monkeypatch):
    import os
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[1]
    repo = tmp_path / "repo"
    files = {
        "app/__init__.py": "",
        "app/cache.py": PY_CACHE,
        "app/repo.py": PY_REPO,
        "app/pool.py": "class Pool:\n    def drain(self):\n        return 1\n",
        "app/service.py": (
            "from .cache import Cache\n"
            "from .pool import Pool\n"
            "from .repo import OrderRepo\n"
            "\n\n"
            "def find(key):\n"
            "    return key\n"
            "\n\n"
            "class Service:\n"
            "    def __init__(self, repo: OrderRepo):\n"
            "        self.repo = repo\n"
            "        self.cache = Cache()\n"
            "\n"
            "    def load(self, key):\n"
            "        return self.repo.find(key)\n"
            "\n"
            "    def peek(self, key):\n"
            "        return self.cache.find(key)\n"
            "\n\n"
            "def run(key, thing):\n"
            "    repo = OrderRepo()\n"
            "    repo.save(key)\n"
            "    thing.drain()\n"
            "    return repo.find(key)\n"
        ),
    }
    for rel_path, source in files.items():
        path = repo / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
    cache = tmp_path / "cache"
    env = os.environ.copy()
    env["PYTHONPATH"] = str(root / "src")
    env["MIMRY_CACHE_HOME"] = str(cache)
    env["MIMRY_NO_GLOBAL_GITIGNORE"] = "1"

    def mimry(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "mimry.cli", *args],
            cwd=repo,
            env=env,
            text=True,
            encoding="utf-8",
            capture_output=True,
            check=False,
        )

    assert mimry("init", "--no-global-gitignore").returncode == 0
    assert mimry("index").returncode == 0
    text = mimry("callees", "run").stdout
    assert "find" in text and "save" in text
    assert "(inferred)" not in text
    assert "drain (name only)" in text
    as_json = json.loads(mimry("callees", "load", "--json").stdout)
    assert [r["resolved_by"] for r in as_json["results"]] == ["type"]
    name_only = mimry("callees", "run", "--json").stdout
    assert '"resolved_by": "name"' in name_only


# Java: an unknown receiver with no import--------------------------


def test_java_unknown_receiver_with_no_import_reaches_nothing(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "src/Helpers.java": (
                "public class Helpers {\n    public static int find() { return 1; }\n}\n"
            ),
            "src/Run.java": (
                "public class Run {\n"
                "    public int go(Object thing) {\n"
                "        return thing.find();\n"
                "    }\n"
                "}\n"
            ),
        },
    )
    assert _calls(graph, "go") == set()


# Python: self, super and a class as the receiver-------------

PY_SUB = """from .repo import BaseRepo


class Sub(BaseRepo):
    def run(self, key):
        self.save(key)
        return super().save(key)
"""


def test_python_self_and_super_reach_a_base_in_another_file(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "app/__init__.py": "",
            "app/repo.py": PY_REPO,
            "app/sub.py": PY_SUB,
        },
    )
    assert _calls(graph, "run") == {("app/repo.py", "save", "EXTRACTED", "type")}


def test_python_class_name_as_receiver_is_a_static_call(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "app/__init__.py": "",
            "app/repo.py": (
                "class OrderRepo:\n    @staticmethod\n    def create(key):\n        return key\n"
            ),
            "app/main.py": (
                "from .repo import OrderRepo\n\n\ndef go(key):\n    return OrderRepo.create(key)\n"
            ),
        },
    )
    assert _calls(graph, "go") == {("app/repo.py", "create", "EXTRACTED", "type")}


# Facts: what the extractors record, per language---------------


def _facts(path: str, source: str, language: str):
    from mimry.core.languages import extract

    return extract(path, source, language=language)


def _by_name(types: list[dict]) -> dict[str, tuple[str, bool]]:
    return {t["name"]: (t["type"], t["field"]) for t in types}


def test_facts_csharp_primary_constructor_and_var(tmp_path):
    result = _facts(
        "a.cs",
        "class Svc(IRepo r) {\n"
        "    public void Go() {\n"
        "        var c = new Cache();\n"
        "        Repo y = new(); \n"
        "    }\n"
        "}\n",
        "csharp",
    )
    types = _by_name(result["receivers"]["types"])
    assert types["r"] == ("IRepo", True)
    assert types["c"] == ("Cache", False)
    assert types["y"] == ("Repo", False)


def test_facts_ts_constructor_property_and_this_assignment():
    result = _facts(
        "a.ts",
        "class Svc {\n"
        "  constructor(private readonly repo: Repo, opt?: Other) {\n"
        "    this.copy = repo;\n"
        "  }\n"
        "  go() {\n"
        "    return this.copy.find(1);\n"
        "  }\n"
        "}\n",
        "typescript",
    )
    types = _by_name(result["receivers"]["types"])
    assert types["repo"] == ("Repo", True)
    assert types["copy"] == ("Repo", True)
    assert types["opt"] == ("Other", False)
    assert [c.get("on") for c in result["calls"]] == [".copy"]


def test_facts_ts_receiver_forms():
    result = _facts(
        "a.ts",
        "class Sub extends Base {\n"
        "  go(repo: Repo, thing: any) {\n"
        "    repo?.find(1);\n"
        "    repo!.find(2);\n"
        "    new Repo().find(3);\n"
        "    super.find(4);\n"
        "    makeIt().find(5);\n"
        "    thing.find(6);\n"
        "  }\n"
        "}\n",
        "typescript",
    )
    # makeIt() is a bare call, so it has no receiver form itself.
    assert [c["on"] for c in result["calls"] if "on" in c] == [
        "repo",
        "repo",
        "new Repo",
        "super",
        "makeIt()",
        "thing",
    ]


def test_facts_go_receiver_method_struct_field_and_two_step():
    result = _facts(
        "a.go",
        "package p\n"
        "type Service struct {\n"
        "\trepo *OrderRepo\n"
        "}\n"
        "func (s *Service) Load(k string) {\n"
        "\ts.repo.Find(k)\n"
        "\tx := &Repo{}\n"
        "\tvar y Repo\n"
        "\tx.Save()\n"
        "\ty.Save()\n"
        "}\n",
        "go",
    )
    receivers = result["receivers"]
    types = _by_name(receivers["types"])
    assert types["s"] == ("Service", False)
    assert types["repo"] == ("OrderRepo", True)
    assert types["x"] == ("Repo", False)
    assert types["y"] == ("Repo", False)
    assert receivers["go_methods"] == [{"type": "Service", "name": "Load", "line_start": 5}]
    assert [c.get("on") for c in result["calls"]] == ["s.repo", "x", "y"]


def test_facts_java_var_and_fields():
    result = _facts(
        "a.java",
        "class A {\n"
        "    private Repo repo;\n"
        "    void go() {\n"
        "        var c = new Cache();\n"
        "        this.repo.find();\n"
        "    }\n"
        "}\n",
        "java",
    )
    types = _by_name(result["receivers"]["types"])
    assert types["repo"] == ("Repo", True)
    assert types["c"] == ("Cache", False)
    assert [c.get("on") for c in result["calls"]] == [".repo"]


def test_facts_python_annotations_unwrap_or_drop():
    import ast

    from mimry.scanner import _python_types

    tree = ast.parse(
        "from typing import Optional\n"
        "def f(a: 'Quoted', b: Optional[Opt], c: Repo | None, d: Left | Right,"
        " e: list[Item], g: Any):\n"
        "    h = Made()\n"
        "    i = lower()\n"
    )
    types = _by_name(_python_types(tree))
    assert types == {
        "a": ("Quoted", False),
        "b": ("Opt", False),
        "c": ("Repo", False),
        "h": ("Made", False),
        "i": ("lower()", False),
    }


def test_a_graph_without_routes_is_not_called_sure():
    from mimry.core.artifacts import call_lookup

    nodes = [_symbol(n, n, "function", "a.py", i) for i, n in enumerate("abc", 1)]
    graph = _graph(nodes, [("a", "b", "EXTRACTED", "scope"), ("b", "c", "EXTRACTED", None)])
    rows = call_lookup(graph, "a", "callees", 2)["results"]
    assert [(r["name"], r["resolved_by"]) for r in rows] == [("b", "scope"), ("c", None)]


# Imported modules and objects -----------------------------------------

PY_STORE = """def find(key):
    return key


class Store:
    def load(self, key):
        return key
"""


def test_python_module_aliases_reach_the_module(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "pkg/__init__.py": "",
            "pkg/store.py": PY_STORE,
            "pkg/use.py": (
                "import pkg.store\n"
                "import pkg.store as st\n"
                "from pkg import store as other\n"
                "\n\n"
                "def find(key):\n"
                "    return None\n"
                "\n\n"
                "def dotted(key):\n"
                "    return pkg.store.find(key)\n"
                "\n\n"
                "def aliased(key):\n"
                "    return st.find(key)\n"
                "\n\n"
                "def from_import(key):\n"
                "    return other.find(key)\n"
            ),
        },
    )
    for caller in ("dotted", "aliased", "from_import"):
        assert _names(_calls(graph, caller)) == {("pkg/store.py", "find")}, caller


def test_python_module_level_and_class_level_names_are_typed(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "pkg/__init__.py": "",
            "pkg/store.py": PY_STORE,
            "pkg/use.py": (
                "from .store import Store\n"
                "\n"
                "shared = Store()\n"
                "\n\n"
                "def by_global(key):\n"
                "    return shared.load(key)\n"
                "\n\n"
                "class Holder:\n"
                "    inner = Store()\n"
                "\n"
                "    def by_field(self, key):\n"
                "        return self.inner.load(key)\n"
            ),
        },
    )
    expected = {("pkg/store.py", "load", "EXTRACTED", "type")}
    assert _calls(graph, "by_global") == expected
    assert _calls(graph, "by_field") == expected


def test_python_untyped_param_hides_the_typed_global(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "pkg/__init__.py": "",
            "pkg/store.py": PY_STORE,
            "pkg/use.py": (
                "from .store import Store\n"
                "\n"
                "shared = Store()\n"
                "\n\n"
                "def go(shared, key):\n"
                "    return shared.load(key)\n"
            ),
        },
    )
    assert _calls(graph, "go") == {("pkg/store.py", "load", "INFERRED", "name")}


def test_python_method_calling_the_same_name_on_another_class(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "use.py": (
                "class Inner:\n"
                "    def load(self, key):\n"
                "        return key\n"
                "\n\n"
                "class Outer:\n"
                "    def __init__(self):\n"
                "        self.inner = Inner()\n"
                "\n"
                "    def load(self, key):\n"
                "        return self.inner.load(key)\n"
            ),
        },
    )
    assert _calls(graph, "load") == {("use.py", "load", "EXTRACTED", "type")}


def test_python_self_never_reaches_a_module_function(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "use.py": (
                "def ghost():\n"
                "    return 1\n"
                "\n\n"
                "class A:\n"
                "    def run(self):\n"
                "        return self.ghost()\n"
            ),
        },
    )
    assert _calls(graph, "run") == set()


def test_python_long_expression_does_not_stop_the_index(tmp_path, monkeypatch):
    # Python 3.11 cannot parse this chain at all; later versions can.
    chain = " + ".join(["'a'"] * 3000)
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "deep.py": f"def deep():\n    return 1\n\n\nBIG = {chain}\n",
            "app.py": "from deep import deep\n\n\ndef go():\n    return deep()\n",
        },
    )
    assert _names(_calls(graph, "go")) == {("deep.py", "deep")}


TS_CLIENT = """export function get(key: string) { return key }

export const orders = {
  charge(id: string) { return id },
}
"""


def test_ts_namespace_and_object_imports(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "web/client.ts": TS_CLIENT,
            "web/page.ts": (
                "import * as api from './client'\n"
                "import { orders } from './client'\n"
                "\n"
                "export function get(key: string) { return null }\n"
                "\n"
                "export function load(key: string) { return api.get(key) }\n"
                "\n"
                "export function pay(id: string) { return orders.charge(id) }\n"
            ),
        },
    )
    assert _names(_calls(graph, "load")) == {("web/client.ts", "get")}
    assert _names(_calls(graph, "pay")) == {("web/client.ts", "charge")}


def test_csharp_null_conditional_call_uses_the_field_type(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "src/Repo.cs": 'public class Repo {\n    public string Find() { return ""; }\n}\n',
            "src/Other.cs": 'public class Other {\n    public string Find() { return ""; }\n}\n',
            "src/Run.cs": (
                "public class Run {\n"
                "    private readonly Repo _repo;\n"
                "    public string Go() { return _repo?.Find(); }\n"
                "}\n"
            ),
        },
    )
    assert _names(_calls(graph, "Go")) == {("src/Repo.cs", "Find")}


def test_go_root_package_is_reached_by_its_module_name(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "go.mod": "module example.com/disk\n\ngo 1.22\n",
            "disk.go": "package disk\n\nfunc Open(p string) string { return p }\n",
            "cmd/main.go": (
                "package main\n"
                "\n"
                'import "example.com/disk"\n'
                "\n"
                'func run() string { return disk.Open("a") }\n'
            ),
        },
    )
    assert _names(_calls(graph, "run")) == {("disk.go", "Open")}


ABSTRACT = {
    "python": {
        "repo.py": (
            "from abc import ABC, abstractmethod\n"
            "\n\n"
            "class Repo(ABC):\n"
            "    @abstractmethod\n"
            "    def find(self): ...\n"
        ),
        "sql.py": (
            "from repo import Repo\n"
            "\n\n"
            "class SqlRepo(Repo):\n"
            "    def find(self):\n"
            "        return 1\n"
        ),
        "run.py": "from repo import Repo\n\n\ndef go(repo: Repo):\n    return repo.find()\n",
    },
    "typescript": {
        "repo.ts": "export abstract class Repo {\n  abstract find(): number\n}\n",
        "sql.ts": (
            "import { Repo } from './repo'\n"
            "export class SqlRepo extends Repo {\n"
            "  find() { return 1 }\n"
            "}\n"
        ),
        "run.ts": (
            "import { Repo } from './repo'\n"
            "export function go(repo: Repo) { return repo.find() }\n"
        ),
    },
    "csharp": {
        "repo.cs": "public abstract class Repo {\n    public abstract int Find();\n}\n",
        "sql.cs": (
            "public class SqlRepo : Repo {\n    public override int Find() { return 1; }\n}\n"
        ),
        "run.cs": "public class Run {\n    public int go(Repo repo) { return repo.Find(); }\n}\n",
    },
}


@pytest.mark.parametrize("lang", ABSTRACT)
def test_an_abstract_class_links_its_implementers(tmp_path, monkeypatch, lang):
    graph = _index(tmp_path, monkeypatch, ABSTRACT[lang])
    assert any(path.startswith("sql.") for path, _ in _names(_calls(graph, "go")))


def test_go_package_name_tells_two_types_apart(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "go.mod": "module example.com/disk\n\ngo 1.22\n",
            "disk.go": "package disk\n\nfunc Remove(p string) {}\n",
            "fat/fat.go": "package fat\n\ntype File struct{}\n\nfunc (f *File) Close() {}\n",
            "ext/ext.go": "package ext\n\ntype File struct{}\n\nfunc (f *File) Close() {}\n",
            "cmd/main.go": (
                "package main\n"
                "\n"
                "import (\n"
                '\t"os"\n'
                '\t"example.com/disk"\n'
                '\t"example.com/disk/ext"\n'
                '\t"example.com/disk/fat"\n'
                ")\n"
                "\n"
                "func one(f *fat.File) { f.Close() }\n"
                "func two(f *ext.File) { f.Close() }\n"
                "func std(f *os.File) { f.Close(); os.Remove(f.Name()) }\n"
                'func root() { disk.Remove("a") }\n'
            ),
        },
    )
    assert _names(_calls(graph, "one")) == {("fat/fat.go", "Close")}
    assert _names(_calls(graph, "two")) == {("ext/ext.go", "Close")}
    assert _calls(graph, "std") == set()
    assert _names(_calls(graph, "root")) == {("disk.go", "Remove")}


# Go packages (#709) ---------------------------------------------------

GO_ENGINE = """package store

type Engine struct{}

func (e *Engine) Load() int {
	return 1
}

func NewEngine() *Engine {
	return &Engine{}
}
"""


def test_go_calls_between_files_of_one_package(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "go.mod": "module example.com/shop\n",
            "store/engine.go": GO_ENGINE,
            "store/run.go": "package store\n\nfunc Run() {\n\tNewEngine()\n}\n",
            "store/engine_test.go": (
                "package store\n\nfunc TestEngine() {\n\tNewEngine()\n\thelper()\n}\n"
            ),
            "store/helper_test.go": "package store\n\nfunc helper() {}\n",
            # The same names in another package are out of reach.
            "other/other.go": "package other\n\nfunc NewEngine() {}\n\nfunc helper() {}\n",
        },
    )
    engine = ("store/engine.go", "NewEngine", "EXTRACTED", "scope")
    assert _calls(graph, "Run") == {engine}
    assert _calls(graph, "TestEngine") == {
        engine,
        ("store/helper_test.go", "helper", "EXTRACTED", "scope"),
    }


def test_go_code_never_reaches_a_test_file(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "store/engine.go": (
                "package store\n\ntype Store interface {\n\tLoad() int\n}\n\n"
                "func Run(s Store, e *Engine) {\n\thelper()\n\ts.Load()\n\te.Reset()\n}\n\n"
                "type Engine struct{}\n\nfunc (e *Engine) Load() int {\n\treturn 1\n}\n"
            ),
            "store/fake_test.go": (
                "package store\n\nfunc helper() {}\n\ntype fake struct{}\n\n"
                "func (f *fake) Load() int {\n\treturn 2\n}\n\n"
                "func (e *Engine) Reset() {}\n\n"
                "func TestReset(e *Engine) {\n\te.Reset()\n}\n"
            ),
        },
    )
    assert _names(_calls(graph, "Run")) == {("store/engine.go", "Load")}
    assert _names(_calls(graph, "TestReset")) == {("store/fake_test.go", "Reset")}


def test_go_external_test_package_needs_its_import(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "go.mod": "module example.com/shop\n",
            "store/engine.go": GO_ENGINE,
            "store/engine_test.go": (
                "package store_test\n\n"
                'import "example.com/shop/store"\n\n'
                "func TestBare() {\n\tNewEngine()\n}\n\n"
                "func TestQualified() {\n\te := store.NewEngine()\n\te.Load()\n}\n"
            ),
        },
    )
    assert _calls(graph, "TestBare") == set()
    assert _calls(graph, "TestQualified") == {
        ("store/engine.go", "NewEngine", "EXTRACTED", "import"),
        ("store/engine.go", "Load", "INFERRED", "type"),
    }


def test_go_bare_call_never_reaches_an_import_or_a_method(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "go.mod": "module example.com/shop\n",
            "store/engine.go": GO_ENGINE,
            "app/run.go": (
                "package app\n\n"
                'import "example.com/shop/store"\n\n'
                "type App struct{}\n\nfunc (a *App) Close() {}\n\n"
                "func Run(Close func()) {\n\tNewEngine()\n\tClose()\n\tstore.NewEngine()\n}\n"
            ),
        },
    )
    assert _calls(graph, "Run") == {("store/engine.go", "NewEngine", "EXTRACTED", "import")}


def test_go_import_paths_and_dot_imports_name_their_own_package(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "go.mod": "module example.com/shop\n",
            "shop.go": "package shop\n\nfunc Error() {}\n\nfunc New() {}\n",
            "kit/kit.go": "package kit\n\nfunc Wait() {}\n",
            "shop_test.go": (
                "package shop_test\n\n"
                'import (\n\t"example.com/other/require"\n\t"example.com/shop"\n)\n\n'
                "func TestLibrary() {\n\trequire.Error()\n}\n\n"
                "func TestRoot() {\n\tshop.New()\n}\n"
            ),
            "dots_test.go": (
                "package shop_test\n\n"
                'import (\n\t. "example.com/shop"\n\t. "example.com/shop/kit"\n)\n\n'
                "func TestDots() {\n\tNew()\n\tWait()\n}\n"
            ),
        },
    )
    assert _calls(graph, "TestLibrary") == set()
    new = ("shop.go", "New", "EXTRACTED", "import")
    assert _calls(graph, "TestRoot") == {new}
    assert _calls(graph, "TestDots") == {new, ("kit/kit.go", "Wait", "EXTRACTED", "import")}


def test_a_function_called_in_place_is_not_a_call_to_the_last_name_in_it():
    from mimry.core.languages import extract

    go = extract("a.go", "package a\n\nfunc F() {\n\tdefer func() {\n\t\tt.Fatal()\n\t}()\n}\n")
    assert [(c["name"], c.get("on")) for c in go["calls"]] == [("Fatal", "t")]
    js = extract("a.js", "(function () {\n  bar.baz();\n})();\n(() => qux())();\n")
    assert [(c["name"], c.get("on")) for c in js["calls"]] == [("baz", "bar"), ("qux", None)]


def test_go_function_per_platform_is_left_unlinked_and_counted(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "p/a_linux.go": "package p\n\nfunc open() {}\n",
            "p/a_windows.go": "package p\n\nfunc open() {}\n",
            "p/run.go": "package p\n\nfunc Run() {\n\topen()\n}\n",
        },
    )
    assert _calls(graph, "Run") == set()
    assert graph["unlinked_calls"] == {"open": {"p/run.go": [4]}}


# Declared return types (#711) -----------------------------------------


def test_go_return_types_link_locals_and_chains(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "go.mod": "module example.com/shop\n",
            "store/engine.go": GO_ENGINE
            + (
                "\nfunc Open(p string) (*Engine, error) {\n\treturn nil, nil\n}\n"
                "\nfunc (e *Engine) Clone() *Engine {\n\treturn e\n}\n"
            ),
            "store/other.go": (
                "package store\n\ntype Other struct{}\n\nfunc (o *Other) Load() {}\n"
            ),
            "app/run.go": (
                "package app\n\n"
                'import (\n\t"os"\n\n\t"example.com/shop/store"\n)\n\n'
                'func Pair() {\n\te, err := store.Open("a")\n\te.Load()\n\terr.Error()\n}\n\n'
                "func Chain() {\n\tstore.NewEngine().Clone().Load()\n}\n\n"
                "func Var() {\n\tvar e = store.NewEngine()\n\te.Load()\n}\n\n"
                'func Library() {\n\tf, _ := os.Open("a")\n\tf.Load()\n}\n'
            ),
        },
    )
    load = ("store/engine.go", "Load", "INFERRED", "type")
    for caller in ("Pair", "Chain", "Var"):
        assert load in _calls(graph, caller)
        assert ("store/other.go", "Load") not in _names(_calls(graph, caller))
    # os is a library, so its file is no Engine and no unlinked call.
    assert _calls(graph, "Library") == set()
    assert "Load" not in graph["unlinked_calls"]


def test_python_return_annotations_link_locals_fields_and_chains(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "app/__init__.py": "",
            "app/repo.py": PY_REPO
            + (
                "\n\ndef make_repo() -> OrderRepo:\n    return OrderRepo()\n"
                "\n\nasync def open_repo() -> OrderRepo | None:\n    return None\n"
                "\n\ndef untyped():\n    return OrderRepo()\n"
            ),
            "app/cache.py": PY_CACHE,
            "app/use.py": (
                "from app.cache import Cache\n"
                "from app.repo import make_repo, open_repo, untyped\n\n\n"
                "class Service:\n"
                "    def __init__(self):\n"
                "        self.repo = make_repo()\n\n"
                "    def field(self, key):\n"
                "        return self.repo.find(key)\n\n"
                "    def get(self) -> Cache:\n"
                "        return Cache()\n\n"
                "    def own(self, key):\n"
                "        cache = self.get()\n"
                "        return cache.find(key)\n\n\n"
                "def local(key):\n    repo = make_repo()\n    return repo.find(key)\n\n\n"
                "def chain(key):\n    return make_repo().save(key)\n\n\n"
                "async def awaited(key):\n"
                "    repo = await open_repo()\n    return repo.find(key)\n"
                "\n\ndef unknown(key):\n    repo = untyped()\n    return repo.find(key)\n"
            ),
        },
    )
    find = ("app/repo.py", "find", "INFERRED", "type")
    for caller in ("field", "local", "awaited"):
        assert find in _calls(graph, caller)
        assert ("app/cache.py", "find") not in _names(_calls(graph, caller))
    assert ("app/repo.py", "save", "INFERRED", "type") in _calls(graph, "chain")
    assert ("app/cache.py", "find", "INFERRED", "type") in _calls(graph, "own")
    assert "find" not in {name for _, name, _, by in _calls(graph, "unknown") if by == "type"}


def test_a_written_type_counts_before_an_assigned_call(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "app/__init__.py": "",
            "app/repo.py": PY_REPO,
            "app/cache.py": PY_CACHE,
            "app/use.py": (
                "from app.repo import OrderRepo\n\n\n"
                "class Request:\n"
                "    repo: OrderRepo | None\n\n"
                "    def load(self, parser):\n"
                "        self.repo = parser.parse()\n\n"
                "    def run(self, key):\n"
                "        return self.repo.find(key)\n"
            ),
        },
    )
    assert _names(_calls(graph, "run")) == {("app/repo.py", "find")}


def test_ts_return_types_link_locals_arrows_and_promises(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "src/repo.ts": (
                "export class Repo {\n  find(k: string): string {\n    return k;\n  }\n}\n"
                "export function makeRepo(): Repo {\n  return new Repo();\n}\n"
                "export const arrowRepo = (): Repo => new Repo();\n"
                "export async function openRepo(): Promise<Repo> {\n  return new Repo();\n}\n"
            ),
            "src/cache.ts": (
                "export class Cache {\n  find(k: string): string {\n    return k;\n  }\n}\n"
            ),
            "src/use.ts": (
                'import { Cache } from "./cache";\n'
                'import { arrowRepo, makeRepo, openRepo } from "./repo";\n'
                "export function local(k: string) {\n  const r = makeRepo();\n  r.find(k);\n}\n"
                "export function arrow(k: string) {\n  const r = arrowRepo();\n  r.find(k);\n}\n"
                "export async function awaited(k: string) {\n"
                "  const r = await openRepo();\n  r.find(k);\n}\n"
                "export function chain(k: string) {\n  makeRepo().find(k);\n}\n"
                "export class Service {\n  repo = makeRepo();\n"
                "  cache(): Cache {\n    return new Cache();\n  }\n"
                "  field(k: string) {\n    this.repo.find(k);\n  }\n"
                "  own(k: string) {\n    const c = this.cache();\n    c.find(k);\n  }\n}\n"
            ),
        },
    )
    for caller in ("local", "arrow", "awaited", "chain", "field"):
        calls = {c for c in _calls(graph, caller) if c[1] == "find"}
        assert calls == {("src/repo.ts", "find", "INFERRED", "type")}, caller
    assert ("src/cache.ts", "find", "INFERRED", "type") in _calls(graph, "own")


def test_csharp_and_java_return_types_link_var_and_chains(tmp_path, monkeypatch):
    graph = _index(
        tmp_path,
        monkeypatch,
        {
            "cs/Repo.cs": (
                "class Repo {\n  public string Find(string k) { return k; }\n}\n"
                "class Cache {\n  public string Find(string k) { return k; }\n}\n"
            ),
            "cs/Use.cs": (
                "class Use {\n  Repo Make() { return new Repo(); }\n"
                "  async Task<Repo> Open() { return new Repo(); }\n"
                "  void CsVar(string k) {\n    var r = Make();\n    r.Find(k);\n  }\n"
                "  async void CsAwait(string k) {\n    var r = await this.Open();\n"
                "    r.Find(k);\n  }\n}\n"
            ),
            "java/Store.java": ("class Store {\n  String find(String k) { return k; }\n}\n"),
            "java/Memo.java": "class Memo {\n  String find(String k) { return k; }\n}\n",
            "java/Main.java": (
                "class Main {\n  static Store make() { return new Store(); }\n"
                "  void javaVar(String k) {\n    var s = make();\n    s.find(k);\n  }\n"
                "  void javaChain(String k) {\n    Main.make().find(k);\n  }\n}\n"
            ),
        },
    )
    for caller in ("CsVar", "CsAwait"):
        found = {c for c in _calls(graph, caller) if c[1] == "Find"}
        assert found == {("cs/Repo.cs", "Find", "INFERRED", "type")}, caller
        assert _cs_target_line(graph, caller) == 2
    for caller in ("javaVar", "javaChain"):
        found = {c for c in _calls(graph, caller) if c[1] == "find"}
        assert found == {("java/Store.java", "find", "INFERRED", "type")}, caller


def _cs_target_line(graph: dict, caller: str) -> int:
    nodes = {n["id"]: n for n in graph["nodes"]}
    return next(
        nodes[e["target"]]["line"]
        for e in graph["edges"]
        if e.get("relation") == "calls"
        and nodes[e["source"]]["label"] == caller
        and nodes[e["target"]]["label"] == "Find"
    )


def test_a_name_set_from_itself_and_a_long_run_stay_unknown():
    from mimry.core.resolve import resolve_calls

    lines = ["x = x.next()"] + [f"v{i + 1} = v{i}.next()" for i in range(3000)]
    types = [
        {
            "name": line.split(" = ")[0],
            "type": line.split(" = ")[1],
            "line_start": 1,
            "line_end": 4000,
            "field": False,
        }
        for line in lines
    ]
    calls = [{"name": "go", "line": 5, "on": "x"}, {"name": "go", "line": 6, "on": "v3000"}]
    symbols = {"a.py": [{"name": "f", "kind": "function", "line_start": 1, "line_end": 9}]}
    assert resolve_calls({"a.py": calls}, symbols, [], declared={"types": {"a.py": types}}) == []


# Calls that could not be linked (#710) --------------------------------

PY_STORES = """class Orders:
    def fetch(self, key):
        return key


class Users:
    def fetch(self, key):
        return key
"""

PY_FETCHERS = """from stores import Orders


def typed(orders: Orders):
    return orders.fetch(1)


def untyped(source):
    return source.fetch(2)


def also_untyped(source):
    return source.fetch(3)
"""


def test_callers_and_impact_say_what_could_not_be_linked(tmp_path, monkeypatch, capsys):
    from mimry.cli import main

    _index(tmp_path, monkeypatch, {"stores.py": PY_STORES, "app.py": PY_FETCHERS})
    root = str(tmp_path / "repo")
    capsys.readouterr()

    def run(*args: str) -> str:
        main(["--root", root, *args])
        return capsys.readouterr().out

    text = '2 other calls to "fetch" could not be linked to a definition: app.py:9, app.py:13'
    assert text in " ".join(run("callers", "fetch", "--line", "2").split())
    # Users.fetch has no linked caller, and the answer still says so.
    none_found = " ".join(run("callers", "fetch", "--line", "7").split())
    assert "No static callers" in none_found and text in none_found
    assert text in " ".join(run("impact", "fetch", "--line", "2").split())

    expected = {
        "name": "fetch",
        "count": 2,
        "calls": [{"path": "app.py", "line": 9}, {"path": "app.py", "line": 13}],
    }
    assert json.loads(run("callers", "fetch", "--line", "2", "--json"))["unlinked"] == expected
    assert json.loads(run("impact", "fetch", "--line", "2", "--json"))["unlinked"] == [expected]
    # Left out when every call is accounted for.
    assert "unlinked" not in json.loads(run("callers", "typed", "--json"))
    assert json.loads(run("impact", "typed", "--json"))["unlinked"] == []


def test_a_common_name_gives_only_its_count():
    from mimry.core.artifacts import unlinked_calls, unlinked_text

    graph = {
        "unlinked_calls": {
            "get": {"a.py": list(range(1, 1500)), "b.ts": [4]},
            "one": {"a.py": [3]},
            "some": {"a.py": [1, 2, 3, 4, 5, 6, 7]},
        }
    }
    many = unlinked_calls(graph, "get", "c.py")
    assert many == {"name": "get", "count": 1499, "calls": []}
    assert unlinked_text(many) == (
        '1,499 other calls to "get" could not be linked to a definition.'
        " Search for them before treating this as every caller."
    )
    assert unlinked_text(unlinked_calls(graph, "one", "c.py")).startswith("1 other call to")
    assert unlinked_text(unlinked_calls(graph, "some", "c.py")).endswith("a.py:5 and 2 more")
    # TypeScript and JavaScript call each other; Python does not.
    assert unlinked_calls(graph, "get", "c.js")["count"] == 1
    assert unlinked_calls(graph, "absent", "c.py") is None
