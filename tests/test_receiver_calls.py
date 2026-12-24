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
    expected = {("app/repo.go", "Find", "INFERRED", "type")}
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
    assert _calls(graph, "Run") == {("app/base.go", "Save", "INFERRED", "type")}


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
    # makeIt() is a bare call, so it has no receiver form.
    assert [c["on"] for c in result["calls"] if "on" in c] == [
        "repo",
        "repo",
        "new Repo",
        "super",
        "?",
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
