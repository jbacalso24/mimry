from __future__ import annotations

import posixpath
import re
from bisect import bisect_left
from collections.abc import Callable
from pathlib import PurePosixPath

from .data_files import is_ci_workflow
from .languages import language_for
from .scip import ScipIndex
from .tsconfig import resolve_ts_alias

SYMBOL_KIND_PRIORITY = {
    "class": 0,
    "interface": 1,
    "function": 2,
    "method": 3,
    "sql_table": 4,
    "table": 4,
    "view": 4,
    "trigger": 4,
    "index": 5,
    "sequence": 5,
}

# Vue and Svelte components import like TypeScript, so their targets
# are probed with the same suffixes.
_JS_EXTENSIONS = (
    ".ts",
    ".tsx",
    ".mts",
    ".cts",
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".vue",
    ".svelte",
)
_TS_ALIAS_LANGUAGES = frozenset(("typescript", "tsx", "javascript", "vue", "svelte"))
# Languages where `from '.'` and `from '..'` name a folder's index file.
_DIRECTORY_IMPORT_LANGUAGES = frozenset(("typescript", "tsx", "javascript", "vue", "svelte"))


# Languages whose quoted and angle includes follow the C rules.
_C_INCLUDE_LANGUAGES = ("c", "cpp", "objc")


def _is_c_family(path: str, overrides: dict[str, str] | None = None) -> bool:
    return language_for(path, overrides) in _C_INCLUDE_LANGUAGES


def _relative_suffixes(importer: str, overrides: dict[str, str] | None = None) -> tuple[str, ...]:
    """Extensions a relative import may omit, by importer language."""
    language = language_for(importer, overrides)
    if language == "ruby":
        return ("", ".rb")
    if language == "php" or language in _C_INCLUDE_LANGUAGES:
        return ("",)  # an include names its file's extension
    return ("", *_JS_EXTENSIONS)


def symbol_selection_key(symbol, rel_path=""):
    """Total, documented order for resolving a symbol reference to one
    definition.

    Kind priority first (a class beats a loose function of the same
    name), then normalized repository-relative path, line start, line
    end, canonical symbol id. Every field is canonical, so the winner
    never depends on input order.
    """
    return (
        SYMBOL_KIND_PRIORITY.get(symbol.get("kind"), 99),
        rel_path,
        symbol.get("line_start") or 0,
        symbol.get("line_end") or 0,
        symbol.get("symbol_id") or symbol.get("name") or "",
    )


def resolve_imports(
    imports: dict[str, list[str]],
    rel_paths: set[str],
    overrides: dict[str, str] | None = None,
    dart_packages: dict[str, list[str]] | None = None,
    go_modules: dict[str, list[str]] | None = None,
    ts_paths: dict[str, dict] | None = None,
    fortran_modules: dict[str, list[str]] | None = None,
    haskell_modules: dict[str, list[str]] | None = None,
    groovy_classes: dict[str, list[str]] | None = None,
    groovy_packages: dict[str, list[str]] | None = None,
) -> list[dict]:
    """Resolve import strings to repo-relative target files.

    Args:
        imports: Dict mapping importer rel_path to list of module
            strings
        rel_paths: Set of all repo-relative file paths that exist
        overrides: Extension-to-language map from mimry.toml, used to
            pick each importer's language
        dart_packages: Pub package name to the directories of the
            pubspec.yaml files that declare it, for `package:` URIs
        go_modules: Go module path to the directories of the go.mod
            files that declare it. A Go import names a package, so it
            can link to one result per .go file in that package.
        ts_paths: Effective tsconfig/jsconfig alias table per config
            folder, from tsconfig.build_ts_paths.
        fortran_modules: Lower-cased Fortran module name to the files
            that define a module of that name, for `use` statements.
        haskell_modules: Haskell module name to the files whose
            `module` header declares it, for `import` statements.
        groovy_classes: Qualified Groovy class name to the files that
            declare it in their package, for `import` statements.
        groovy_packages: Groovy package name to the files of that
            package, for wildcard imports such as `a.b.*`.

    Returns:
        Sorted list of {"importer": str, "target": str,
        "confidence": str}. Confidence is "EXTRACTED" (rule 1/2, and
        a unique Fortran or Haskell module) or "INFERRED" (rule 3/4).
        Unresolvable imports are dropped; no result for ambiguous
        rule-4 matches.
    """
    results = []
    go_package_files = _build_go_package_files(rel_paths) if go_modules else {}

    # Precompute suffix lookup for rule 4 efficiency
    suffix_lookup = _build_suffix_lookup(rel_paths)

    # Importers matching whole path suffixes (C headers, Lua and Perl
    # modules, PowerShell module names) share one exact lookup.
    exact_lookup = {}
    for importer in imports.keys():
        if _is_c_family(importer, overrides) or (
            language_for(importer, overrides) in _SUFFIX_INDEX_LANGUAGES
        ):
            exact_lookup = _build_suffix_lookup(rel_paths, keep_extension=True)
            break

    # Python package roots (src/ layouts) share one lookup per pass.
    package_roots = _build_package_roots(rel_paths)
    pascal_units = _build_pascal_units(rel_paths)

    for importer, module_list in imports.items():
        is_go = language_for(importer, overrides) == "go"
        is_groovy = language_for(importer, overrides) == "groovy"
        for module in module_list:
            if is_go:
                targets = _resolve_go(module, go_modules or {}, go_package_files)
            elif is_groovy and module.endswith(".*"):
                targets = _resolve_groovy_wildcard(
                    importer, module, groovy_classes or {}, groovy_packages or {}
                )
            else:
                target = _resolve_groovy_class(module, groovy_classes or {}) if is_groovy else None
                if target is None:
                    target = _resolve_import(
                        importer,
                        module,
                        rel_paths,
                        suffix_lookup,
                        exact_lookup,
                        overrides,
                        package_roots,
                        dart_packages,
                        ts_paths=ts_paths,
                        fortran_modules=fortran_modules,
                        haskell_modules=haskell_modules,
                        pascal_units=pascal_units,
                    )
                targets = [target] if target else []
            for target in targets:
                results.append(
                    {
                        "importer": importer,
                        "target": target["path"],
                        "confidence": target["confidence"],
                    }
                )

    # Sort deterministically by (importer, target)
    results.sort(key=lambda r: (r["importer"], r["target"]))
    return results


def _resolve_import(
    importer: str,
    module: str,
    rel_paths: set[str],
    suffix_lookup: dict,
    exact_lookup: dict | None = None,
    overrides: dict[str, str] | None = None,
    package_roots: dict | None = None,
    dart_packages: dict[str, list[str]] | None = None,
    ts_paths: dict[str, dict] | None = None,
    fortran_modules: dict[str, list[str]] | None = None,
    pascal_units: dict[str, list[str]] | None = None,
    haskell_modules: dict[str, list[str]] | None = None,
) -> dict | None:
    """Try to resolve a single import against available paths.

    Returns {"path": str, "confidence": str} or None if unresolvable.
    Apply rules in order; first unambiguous match wins.
    """
    if exact_lookup is None:
        exact_lookup = {}

    # Sanitize module string
    module = module.strip() if module else ""
    if not module:
        return None

    # Shell, PowerShell, Lua, Perl, Zig and the newer script-style
    # languages follow their own rules.
    language = language_for(importer, overrides)
    if module in (".", ".."):
        # Only JS/TS name a folder this way. Normalize to the trailing
        # slash form that rule 1 resolves to the folder's index file.
        if language not in _DIRECTORY_IMPORT_LANGUAGES:
            return None
        module += "/"
    if language == "fortran":
        return _resolve_fortran(importer, module, rel_paths, fortran_modules or {})
    if language == "haskell":
        return _resolve_haskell(importer, module, rel_paths, exact_lookup, haskell_modules or {})
    if language == "pascal":
        return _resolve_pascal(importer, module, rel_paths, pascal_units or {})
    if language == "yaml" and is_ci_workflow(PurePosixPath(importer)):
        return _resolve_workflow(importer, module, rel_paths)
    if language in _SCRIPT_RESOLVERS:
        return _SCRIPT_RESOLVERS[language](importer, module, rel_paths, exact_lookup)
    if language == "dart":
        return _resolve_dart(importer, module, rel_paths, dart_packages or {})
    if language == "rust":
        result = _resolve_rust(importer, module, rel_paths)
        if result:
            return result
    # A bare Objective-C module is `@import Foundation;`, a framework
    # and never a file. Includes always keep a "./" or "<" form (see
    # _c_include).
    if language == "objc" and not module.startswith((".", "<")):
        return None

    # System include (C/C++): <path/to/file.h>
    if module.startswith("<") and module.endswith(">"):
        return _exact_suffix_match(module[1:-1], exact_lookup)

    # Rule 1: Relative specifier (JS/TS/C/C++) - starts with ./ or ../
    if module.startswith("./") or module.startswith("../"):
        result = _rule1_relative(importer, module, rel_paths, overrides)
        if result:
            return result
        # For C-family, also try exact match after rule 1 fails
        if _is_c_family(importer, overrides):
            return _exact_suffix_match(module, exact_lookup)
        return None

    # Python relative import. The leading-dot count is ImportFrom.level,
    # so one dot stays in the current package and each additional dot
    # climbs a package.
    if module.startswith("."):
        return _rule1_python_relative(importer, module, rel_paths)

    # Rule 2: Dotted absolute module (Python) - contains . and no /
    if "." in module and "/" not in module and importer.endswith(".py"):
        return _rule2_dotted_absolute(module, rel_paths, package_roots)
    # A dotted module from a non-Python importer is a Java/Kotlin-style
    # package, not a module path. Rule 2 probes <module>.py and
    # <module>/__init__.py, so returning its verdict for
    # `com.app.model.User` discarded the import before rule 4 ever saw
    # it. Rule 3 declines anything dotted, so control reaches the suffix
    # match, which resolves it or emits nothing.

    # Rule 3: Dotted/bare module relative to importer's package (Python)
    result = _rule3_relative_to_package(importer, module, rel_paths)
    if result:
        return result

    # A bare Python module (`import pkg`) is absolute too. Rule 3 gets
    # the first look because a bare name is also the importer-relative
    # form.
    bare_python = "/" not in module and "." not in module and importer.endswith(".py")
    if bare_python:
        result = _rule2_dotted_absolute(module, rel_paths, package_roots)
        if result:
            return result

    # tsconfig/jsconfig path aliases and baseUrl, through the nearest
    # config. A hit is exact, so it beats the suffix guess below.
    if ts_paths and language in _TS_ALIAS_LANGUAGES:
        result = resolve_ts_alias(importer, module, rel_paths, ts_paths)
        if result:
            return result

    # Inside a package a bare name is absolute, so it resolves from the
    # package roots above or not at all. The suffix match below would
    # link `from types import X` in pkg/utils.py to a sibling types.py.
    if bare_python and _in_python_package(importer, rel_paths):
        return None

    # Rule 4: Suffix match
    return _rule4_suffix_match(module, rel_paths, suffix_lookup, importer, overrides)


def _in_python_package(importer: str, rel_paths: set[str]) -> bool:
    """True when the importer's folder is a Python package."""
    return posixpath.join(posixpath.dirname(importer), "__init__.py") in rel_paths


_SUFFIX_INDEX_LANGUAGES = frozenset(
    ("lua", "perl", "powershell", "elixir", "haskell", "ocaml", "ocaml_interface", "proto")
)


def _resolve_script_path(importer: str, path: str, rel_paths: set[str]) -> dict | None:
    """A Bash or PowerShell path, relative to the importing file.

    The file must exist exactly there: no extension probing and no
    search by basename. An unexpanded `$variable` means we cannot know
    where the path points, so it resolves to nothing.
    """
    path = path.replace("\\", "/")
    if not path or "$" in path:
        return None
    candidate = posixpath.normpath(posixpath.join(posixpath.dirname(importer), path))
    if candidate in rel_paths:
        return {"path": candidate, "confidence": "EXTRACTED"}
    return None


def _resolve_bash(
    importer: str, module: str, rel_paths: set[str], exact_lookup: dict
) -> dict | None:
    return _resolve_script_path(importer, module, rel_paths)


def _resolve_proto(
    importer: str, module: str, rel_paths: set[str], exact_lookup: dict
) -> dict | None:
    """A proto import is a path with its extension, under a proto root,
    so it matches a file by its whole path suffix.
    """
    return _exact_suffix_match(module, exact_lookup)


def _resolve_workflow(importer: str, module: str, rel_paths: set[str]) -> dict | None:
    """A script a workflow's `run` step calls. The path is relative to
    the folder that holds `.github`, and must exist exactly there and
    stay inside that folder.
    """
    root = posixpath.dirname(posixpath.dirname(posixpath.dirname(importer)))
    candidate = posixpath.normpath(posixpath.join(root or ".", module))
    if root and not candidate.startswith(root + "/"):
        return None
    if candidate in rel_paths:
        return {"path": candidate, "confidence": "EXTRACTED"}
    return None


def _resolve_powershell(
    importer: str, module: str, rel_paths: set[str], exact_lookup: dict
) -> dict | None:
    """Dot-sourced files and Import-Module / `using module` arguments.

    A path (contains a separator or ends in a PowerShell extension) is
    relative to the importer. A bare name resolves only when exactly one
    repo file is `<Name>.psm1` or `<Name>/<Name>.psm1` as a path suffix.
    """
    if "/" in module or "\\" in module or module.lower().endswith((".psm1", ".psd1", ".ps1")):
        return _resolve_script_path(importer, module, rel_paths)
    if "$" in module:
        return None
    matches = exact_lookup.get(f"{module}.psm1", [])
    if len(matches) == 1:
        return {"path": matches[0], "confidence": "INFERRED"}
    return None


def _resolve_lua(
    importer: str, module: str, rel_paths: set[str], exact_lookup: dict
) -> dict | None:
    """Lua `a.b` is `a/b.lua` or `a/b/init.lua` as a unique path suffix.

    A unique match under the importer's top-level directory wins over a
    match elsewhere; otherwise an ambiguous name resolves to nothing.
    """
    base = module.replace(".", "/")
    candidates = sorted(
        {*exact_lookup.get(f"{base}.lua", []), *exact_lookup.get(f"{base}/init.lua", [])}
    )
    if "/" in importer:
        top = importer.split("/", 1)[0] + "/"
        local = [path for path in candidates if path.startswith(top)]
        if len(local) == 1:
            return {"path": local[0], "confidence": "INFERRED"}
    if len(candidates) == 1:
        return {"path": candidates[0], "confidence": "INFERRED"}
    return None


def _resolve_perl(
    importer: str, module: str, rel_paths: set[str], exact_lookup: dict
) -> dict | None:
    """Perl `Foo::Bar` is `Foo/Bar.pm` as a unique path suffix."""
    matches = exact_lookup.get(module.replace("::", "/") + ".pm", [])
    if len(matches) == 1:
        return {"path": matches[0], "confidence": "INFERRED"}
    return None


def _resolve_zig(
    importer: str, module: str, rel_paths: set[str], exact_lookup: dict
) -> dict | None:
    """`@import("x.zig")` relative to the importer. `@import("std")` and
    other package names are recorded but never resolve.
    """
    if not module.endswith(".zig"):
        return None
    return _resolve_script_path(importer, module, rel_paths)


def _unique_path_suffix(exact_lookup: dict, path: str) -> dict | None:
    """The one repo file whose path ends with ``path``, or None."""
    matches = exact_lookup.get(path, [])
    if len(matches) == 1:
        return {"path": matches[0], "confidence": "INFERRED"}
    return None


def _snake_case(name: str) -> str:
    """Elixir's Macro.underscore: `MyApp` is `my_app`, `HTTPServer` is
    `http_server`.
    """
    name = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", name)
    return re.sub(r"([a-z\d])([A-Z])", r"\1_\2", name).lower()


def _resolve_elixir(
    importer: str, module: str, rel_paths: set[str], exact_lookup: dict
) -> dict | None:
    """Elixir `Foo.BarBaz` is `foo/bar_baz.ex`, a unique path suffix."""
    path = "/".join(_snake_case(part) for part in module.split(".")) + ".ex"
    return _unique_path_suffix(exact_lookup, path)


def _resolve_groovy_class(module: str, classes: dict[str, list[str]]) -> dict | None:
    """`import a.b.C` is the one file that declares class `a.b.C`.

    Failing that, the parent name is tried, for a static import such as
    `a.b.C.m` and for a nested class. Several declarers name nothing.
    """
    files = classes.get(module, [])
    if not files:
        parent = module.rpartition(".")[0]
        files = classes.get(parent, []) if parent else []
    if len(files) == 1:
        return {"path": files[0], "confidence": "EXTRACTED"}
    return None


def _resolve_groovy_wildcard(
    importer: str,
    module: str,
    classes: dict[str, list[str]],
    packages: dict[str, list[str]],
) -> list:
    """`import static a.b.C.*` is the class file of `a.b.C` when one
    file declares it. A plain `import a.b.C.*` is the package `a.b.C`.
    When that package is missing and one other file declares class
    `a.b.C`, its nested types live there, so that file is linked.
    """
    static = module.startswith("static ")
    prefix = module.removeprefix("static ")[:-2]
    files = classes.get(prefix, [])
    if static and len(files) == 1 and files[0] != importer:
        return [{"path": files[0], "confidence": "EXTRACTED"}]
    targets = _resolve_groovy_package(importer, prefix, packages)
    others = [path for path in files if path != importer]
    if not targets and len(others) == 1:
        return [{"path": others[0], "confidence": "EXTRACTED"}]
    return targets


def _resolve_groovy_package(importer: str, package: str, packages: dict[str, list[str]]) -> list:
    """`import a.b.*` links to every file of package `a.b`, but not to
    the importer itself.
    """
    return [
        {"path": path, "confidence": "EXTRACTED"}
        for path in sorted(packages.get(package, []))
        if path != importer
    ]


def _resolve_haskell(
    importer: str,
    module: str,
    rel_paths: set[str],
    exact_lookup: dict,
    declared: dict[str, list[str]],
) -> dict | None:
    """`import X.Y` is the one file whose `module X.Y` header declares
    it. Otherwise the one file at `X/Y.hs` or `X/Y.lhs` under any
    folder. Several matches name nothing.
    """
    files = declared.get(module, [])
    if len(files) == 1:
        return {"path": files[0], "confidence": "EXTRACTED"}
    base = module.replace(".", "/")
    files = exact_lookup.get(base + ".hs", []) + exact_lookup.get(base + ".lhs", [])
    if len(files) == 1:
        return {"path": files[0], "confidence": "EXTRACTED"}
    return None


def _resolve_ocaml(
    importer: str, module: str, rel_paths: set[str], exact_lookup: dict
) -> dict | None:
    """OCaml `Foo_bar` is `foo_bar.ml` (or `.mli`) as a unique path
    suffix. A dotted path names no file this way.
    """
    if "." in module:
        return None
    stem = module[:1].lower() + module[1:]
    return _unique_path_suffix(exact_lookup, stem + ".ml") or _unique_path_suffix(
        exact_lookup, stem + ".mli"
    )


def _resolve_r(importer: str, module: str, rel_paths: set[str], exact_lookup: dict) -> dict | None:
    """`source("x.R")` is relative to the importing file, then to the
    repo root. A package named by library() never resolves.
    """
    if not module.lower().endswith(".r"):
        return None
    found = _resolve_script_path(importer, module, rel_paths)
    if found is None and posixpath.normpath(module) in rel_paths:
        found = {"path": posixpath.normpath(module), "confidence": "INFERRED"}
    return found


def _resolve_solidity(
    importer: str, module: str, rel_paths: set[str], exact_lookup: dict
) -> dict | None:
    """`./x.sol` and `../x.sol` are relative to the importing file.
    Any other path is tried from the repo root, then as a package under
    node_modules/ or lib/, then as a Foundry library, where
    `forge-std/Test.sol` is lib/forge-std/src/Test.sol. remappings.txt
    is not read, so a renamed prefix finds nothing.
    """
    if module.startswith(("./", "../")):
        return _resolve_script_path(importer, module, rel_paths)
    package, _, rest = module.partition("/")
    candidates = [module, f"node_modules/{module}", f"lib/{module}"]
    if rest:
        candidates.append(f"lib/{package}/src/{rest}")
    for candidate in candidates:
        candidate = posixpath.normpath(candidate)
        if candidate in rel_paths:
            return {"path": candidate, "confidence": "INFERRED"}
    return None


# Modules the compiler ships. No repo file defines them.
_FORTRAN_INTRINSIC_MODULES = frozenset(("iso_fortran_env", "iso_c_binding", "omp_lib", "mpi"))


def _resolve_fortran(
    importer: str, module: str, rel_paths: set[str], modules: dict[str, list[str]]
) -> dict | None:
    """`use name` is the one file that defines `module name`, compared
    without case. An include path (marked with "./" or "/") is relative
    to the importing file. Intrinsic modules never resolve.
    """
    if module.startswith(("./", "../", "/")):
        return _resolve_script_path(importer, module, rel_paths)
    name = module.lower()
    if name in _FORTRAN_INTRINSIC_MODULES or name.startswith("ieee_"):
        return None
    matches = modules.get(name, [])
    if len(matches) == 1:
        return {"path": matches[0], "confidence": "EXTRACTED"}
    return None


# Pascal source files, which name a unit after their file.
_PASCAL_UNIT_EXTENSIONS = (".pas", ".pp")


def _build_pascal_units(rel_paths: set[str]) -> dict[str, list[str]]:
    """Lower-cased unit name to its .pas and .pp files."""
    units: dict[str, list[str]] = {}
    for path in sorted(rel_paths):
        stem, ext = posixpath.splitext(posixpath.basename(path))
        if ext.lower() in _PASCAL_UNIT_EXTENSIONS:
            units.setdefault(stem.lower(), []).append(path)
    return units


def _resolve_pascal(
    importer: str, module: str, rel_paths: set[str], units: dict[str, list[str]]
) -> dict | None:
    """`uses X in 'path'` is a path relative to the importing file. A
    unit name `Foo.Bar` is the one file `Foo.Bar.pas` or `.pp` anywhere
    in the repo, compared without case.
    """
    if "/" in module or module.lower().endswith((".pas", ".pp", ".inc")):
        return _resolve_script_path(importer, module, rel_paths)
    matches = units.get(module.lower(), [])
    if len(matches) == 1:
        return {"path": matches[0], "confidence": "INFERRED"}
    return None


def _resolve_julia(
    importer: str, module: str, rel_paths: set[str], exact_lookup: dict
) -> dict | None:
    """`include("x.jl")` relative to the importing file. A `using` or
    `import` names a package, which never resolves.
    """
    if not module.endswith(".jl"):
        return None
    return _resolve_script_path(importer, module, rel_paths)


def _resolve_dart(
    importer: str, module: str, rel_paths: set[str], packages: dict[str, list[str]]
) -> dict | None:
    """Dart `package:<name>/<path>` through the one pubspec named
    <name>, or a relative URI beside the importer. `dart:` URIs never
    resolve.
    """
    if module.startswith("package:"):
        name, slash, path = module[len("package:") :].partition("/")
        pubspec_dirs = packages.get(name, [])
        if len(pubspec_dirs) != 1 or not slash or not path:
            return None
        candidate = posixpath.normpath(posixpath.join(pubspec_dirs[0], "lib", path))
        if candidate in rel_paths:
            return {"path": candidate, "confidence": "INFERRED"}
        return None
    if ":" in module:
        return None
    return _resolve_script_path(importer, module, rel_paths)


def _rust_crate_root(importer: str, rel_paths: set[str]) -> str | None:
    """Folder of the nearest lib.rs or main.rs above the importer."""
    parts = posixpath.dirname(importer).split("/") if "/" in importer else []
    for depth in range(len(parts), -1, -1):
        folder = "/".join(parts[:depth])
        if any(posixpath.join(folder, root) in rel_paths for root in ("lib.rs", "main.rs")):
            return folder
    return None


def _rust_module_dir(importer: str) -> str:
    """Folder that holds the child modules of the importer's module.

    mod.rs, lib.rs and main.rs own their folder. Any other file `a.rs`
    owns the folder `a/` beside it (Rust 2018 layout).
    """
    folder, name = posixpath.split(importer)
    if name in ("mod.rs", "lib.rs", "main.rs"):
        return folder
    return posixpath.join(folder, name[: -len(".rs")])


def _rust_module_file(base: str, segments: list[str], rel_paths: set[str]) -> str | None:
    """File of the longest leading run of segments under base, as
    `a/b.rs` or `a/b/mod.rs`.

    The last segment is often an item (`use crate::a::b::Item`), so
    shorter runs are tried after the longest one.
    """
    for count in range(len(segments), 0, -1):
        stem = posixpath.join(base, *segments[:count])
        for path in (stem + ".rs", posixpath.join(stem, "mod.rs")):
            if path in rel_paths:
                return path
    return None


def _resolve_rust(importer: str, module: str, rel_paths: set[str]) -> dict | None:
    """Rust `use` and `mod` paths to the file that defines the module.

    `crate::` starts at the crate root, `self::` at the importer's
    module and `super::` at its parent. An unprefixed path is looked up
    in the importer's module, as a Rust 2018 `use` of a sibling module
    is. A bare name is a `mod x;` declaration. Anything not found falls
    through to the suffix match.
    """
    segments = module.split("::")
    prefix = segments[0]
    base = _rust_module_dir(importer)
    if prefix == "crate":
        root = _rust_crate_root(importer, rel_paths)
        if root is None:
            return None
        base, segments = root, segments[1:]
    elif prefix == "self":
        segments = segments[1:]
    elif prefix == "super":
        while segments and segments[0] == "super":
            base, segments = posixpath.dirname(base), segments[1:]
    if not segments or not all(segments):
        return None
    path = _rust_module_file(base, segments, rel_paths)
    if path is None:
        return None
    # Only a path the module tree names outright is certain.
    exact = prefix in ("crate", "self", "super") or len(segments) == 1
    return {"path": path, "confidence": "EXTRACTED" if exact else "INFERRED"}


def _build_go_package_files(rel_paths: set[str]) -> dict[str, list[str]]:
    """Map each folder to its sorted .go files, test files excluded."""
    packages: dict[str, list[str]] = {}
    for path in sorted(rel_paths):
        if path.endswith(".go") and not path.endswith("_test.go"):
            packages.setdefault(posixpath.dirname(path), []).append(path)
    return packages


def _resolve_go(
    module: str, go_modules: dict[str, list[str]], package_files: dict[str, list[str]]
) -> list[dict]:
    """A Go import path to the .go files of the package it names.

    The longest go.mod module path that the import equals or extends
    maps the rest of the path onto that go.mod's folder. The standard
    library and third-party paths match no module, so they name nothing
    and never fall through to the suffix match.
    """
    best = None
    for name in go_modules:
        if module == name or module.startswith(name + "/"):
            if best is None or len(name) > len(best):
                best = name
    if best is None or len(go_modules[best]) != 1:
        return []
    rest = module[len(best) :].lstrip("/")
    package_dir = posixpath.normpath(posixpath.join(go_modules[best][0], rest))
    if package_dir == ".":
        package_dir = ""
    return [
        {"path": path, "confidence": "EXTRACTED"} for path in package_files.get(package_dir, [])
    ]


def _resolve_css(
    importer: str, module: str, rel_paths: set[str], exact_lookup: dict
) -> dict | None:
    """`@import "x.css"` and `url(x.css)` are relative to the importing
    file. A bare package path such as `bootstrap/dist/css/bootstrap.css`
    is under node_modules/.
    """
    found = _resolve_script_path(importer, module, rel_paths)
    if found or module.startswith(("./", "../")):
        return found
    candidate = posixpath.normpath("node_modules/" + module)
    if candidate in rel_paths:
        return {"path": candidate, "confidence": "INFERRED"}
    return None


def _sass_candidates(module: str) -> list[str]:
    """The files a Sass module path may name, before a folder is added:
    the partial or plain file, or the folder's _index file. A module
    that spells its extension names that file, or its partial.
    """
    directory, _, name = module.rpartition("/")
    prefix = directory + "/" if directory else ""
    if name.endswith((".scss", ".css")):
        bare = name.removeprefix("_")
        return [prefix + name, prefix + "_" + bare]
    stem = name.removeprefix("_")
    return [
        f"{prefix}_{stem}.scss",
        f"{prefix}{stem}.scss",
        f"{prefix}_{stem}/_index.scss",
        f"{prefix}{stem}/_index.scss",
    ]


def _resolve_scss(
    importer: str, module: str, rel_paths: set[str], exact_lookup: dict
) -> dict | None:
    """Sass partials (`_vars.scss`), plain files and folder indexes, the
    way `@use "base/vars"` finds them: relative to the importing file,
    then the repo root, then node_modules/. `~pkg/x` and a bare package
    path go to node_modules/ only, and a `./` or `../` path stays
    relative to the importing file.
    """
    folder = posixpath.dirname(importer)
    here = folder + "/" if folder else ""
    if module.startswith("~"):
        bases = [("node_modules/", "INFERRED")]
        module = module[1:]
    elif module.startswith(("./", "../")):
        bases = [(here, "EXTRACTED")]
    else:
        bases = [(here, "EXTRACTED"), ("", "INFERRED"), ("node_modules/", "INFERRED")]
    for base, confidence in bases:
        for candidate in _sass_candidates(module):
            path = posixpath.normpath(base + candidate)
            if path in rel_paths:
                return {"path": path, "confidence": confidence}
    return None


def _resolve_html(
    importer: str, module: str, rel_paths: set[str], exact_lookup: dict
) -> dict | None:
    """A page's stylesheet or script. A path from the repo root starts
    with `/`, and when nothing is there it is tried in public/ and
    static/. Any other path is relative to the page.
    """
    if not module.startswith("/"):
        return _resolve_script_path(importer, module, rel_paths)
    path = module.lstrip("/")
    for base, confidence in (("", "EXTRACTED"), ("public/", "INFERRED"), ("static/", "INFERRED")):
        candidate = posixpath.normpath(base + path)
        if candidate in rel_paths:
            return {"path": candidate, "confidence": confidence}
    return None


def _resolve_hcl(
    importer: str, module: str, rel_paths: set[str], exact_lookup: dict
) -> dict | None:
    """A Terraform module `source` that is a local folder: its main.tf,
    or else its first .tf file. Registry and git sources name no file
    here, so they resolve to nothing.
    """
    if not module.startswith(("./", "../")):
        return None
    folder = posixpath.normpath(posixpath.join(posixpath.dirname(importer), module))
    folder = "" if folder == "." else folder
    main = posixpath.join(folder, "main.tf")
    if main in rel_paths:
        return {"path": main, "confidence": "EXTRACTED"}
    files = sorted(p for p in rel_paths if p.endswith(".tf") and posixpath.dirname(p) == folder)
    if files:
        return {"path": files[0], "confidence": "EXTRACTED"}
    return None


def _resolve_xml(
    importer: str, module: str, rel_paths: set[str], exact_lookup: dict
) -> dict | None:
    """An XML import or include, relative to the importing file. A
    schema or class name that is not a path names no file.
    """
    return _resolve_script_path(importer, module, rel_paths)


_SCRIPT_RESOLVERS = {
    "bash": _resolve_bash,
    "powershell": _resolve_powershell,
    "lua": _resolve_lua,
    "perl": _resolve_perl,
    "zig": _resolve_zig,
    "elixir": _resolve_elixir,
    "ocaml": _resolve_ocaml,
    "ocaml_interface": _resolve_ocaml,
    "r": _resolve_r,
    "julia": _resolve_julia,
    "solidity": _resolve_solidity,
    "css": _resolve_css,
    "scss": _resolve_scss,
    "html": _resolve_html,
    "hcl": _resolve_hcl,
    "xml": _resolve_xml,
    "proto": _resolve_proto,
}


def _exact_suffix_match(path: str, exact_lookup: dict) -> dict | None:
    """Match path in exact_lookup, dropping . and .. segments."""
    # Normalize the path by dropping . and .. segments
    parts = path.split("/")
    normalized_parts = []
    for part in parts:
        if part == ".." or part == ".":
            continue
        normalized_parts.append(part)
    normalized = "/".join(normalized_parts)

    match = exact_lookup.get(normalized)
    if match and len(match) == 1:
        return {"path": match[0], "confidence": "INFERRED"}
    return None


def _rule1_relative(
    importer: str, module: str, rel_paths: set[str], overrides: dict[str, str] | None = None
) -> dict | None:
    """Rule 1: Relative specifier (JS/TS/C/C++/Ruby).

    Base = importer's directory
    Join base + module, normalize away ./ and ../
    Probe: exact path, then +suffixes, then +/index+suffixes
    Confidence: EXTRACTED
    """
    importer_dir = posixpath.dirname(importer)

    # Join and normalize. A root-level importer makes the folder ".",
    # which is no path prefix at all.
    candidate = posixpath.normpath(posixpath.join(importer_dir, module))
    if candidate == ".":
        candidate = ""

    # A trailing slash names a folder, so only its index file can match.
    suffixes = () if module.endswith("/") else _relative_suffixes(importer, overrides)

    # Probe: exact path and with suffixes
    for suffix in suffixes:
        with_suffix = candidate + suffix
        if with_suffix in rel_paths:
            return {"path": with_suffix, "confidence": "EXTRACTED"}

    # Probe: /index with JS extensions only when not Ruby/C-family
    language = language_for(importer, overrides)
    if language not in ("ruby", "php", *_C_INCLUDE_LANGUAGES):
        index_base = posixpath.join(candidate, "index")
        for ext in _JS_EXTENSIONS:
            with_index = index_base + ext
            if with_index in rel_paths:
                return {"path": with_index, "confidence": "EXTRACTED"}

    return None


def _rule1_python_relative(importer: str, module: str, rel_paths: set[str]) -> dict | None:
    """Resolve a Python leading-dot import by its declared level."""
    level = len(module) - len(module.lstrip("."))
    module_name = module[level:]
    if not module_name:
        return None
    package_dir = posixpath.dirname(importer)
    for _ in range(level - 1):
        package_dir = posixpath.dirname(package_dir)
    candidate = posixpath.join(package_dir, module_name.replace(".", "/"))
    for path in (candidate + ".py", posixpath.join(candidate, "__init__.py")):
        if path in rel_paths:
            return {"path": path, "confidence": "EXTRACTED"}
    return None


def _module_file(prefix: str, rel_paths: set[str]) -> str | None:
    """The file that makes `prefix` a module, or None.

    Probes `<prefix>.py` then `<prefix>/__init__.py`.
    """
    for path in (prefix + ".py", prefix + "/__init__.py"):
        if path in rel_paths:
            return path
    return None


def _build_package_roots(rel_paths: set[str]) -> dict[str, list[str]]:
    """Map each top-level Python name to the folders that hold it.

    A folder R (never the repository root) is a root for name `a` when
    `R/a/__init__.py` or `R/a.py` exists and R has no `__init__.py`, so
    `a` is top-level at R rather than a subpackage of it. Built once per
    resolve pass; roots are sorted so the lookup is deterministic.
    """
    package_dirs = {p[: -len("/__init__.py")] for p in rel_paths if p.endswith("/__init__.py")}
    roots: dict[str, set[str]] = {}
    for path in rel_paths:
        if not path.endswith(".py"):
            continue
        folder, _, name = path.rpartition("/")
        if name == "__init__.py":
            root, _, top = folder.rpartition("/")
        else:
            root, top = folder, name[: -len(".py")]
        if not root or not top or root in package_dirs:
            continue
        roots.setdefault(top, set()).add(root)
    return {top: sorted(found) for top, found in roots.items()}


def _rule2_dotted_absolute(
    module: str, rel_paths: set[str], package_roots: dict | None = None
) -> dict | None:
    """Rule 2: Absolute Python module, dotted (`a.b.c`) or bare (`a`).

    Module contains no /
    Candidate = module with . replaced by /
    Probe the repository root: <candidate>.py then
    <candidate>/__init__.py. Otherwise probe each package root R for
    the top-level name (src/ layouts): R/<candidate>.py then
    R/<candidate>/__init__.py. One root that resolves wins. Several
    resolving roots prefer the one named src (or ending in /src) when
    exactly one is; otherwise no edge.
    Confidence: EXTRACTED
    """
    candidate = module.replace(".", "/")

    root_hit = _module_file(candidate, rel_paths)
    if root_hit:
        return {"path": root_hit, "confidence": "EXTRACTED"}

    hits = []
    for root in (package_roots or {}).get(module.split(".", 1)[0], []):
        path = _module_file(posixpath.join(root, candidate), rel_paths)
        if path:
            hits.append((root, path))
    if len(hits) == 1:
        return {"path": hits[0][1], "confidence": "EXTRACTED"}
    src_hits = [hit for hit in hits if hit[0] == "src" or hit[0].endswith("/src")]
    if len(src_hits) == 1:
        return {"path": src_hits[0][1], "confidence": "EXTRACTED"}
    return None


def _rule3_relative_to_package(importer: str, module: str, rel_paths: set[str]) -> dict | None:
    """Rule 3: Relative to importer's package (Python).

    Only a script folder (no __init__.py) puts its own folder on the
    import path, so inside a package a bare name is never importer-
    relative: Python 3 absolute imports do not look at siblings.
    Only applies to bare module names (no / or .).
    Confidence: INFERRED
    """
    # Only apply to bare module names (no / or .)
    if "/" in module or "." in module:
        return None

    if _in_python_package(importer, rel_paths):
        return None
    importer_dir = posixpath.dirname(importer)

    # Try as module in importer's directory
    candidate = posixpath.join(importer_dir, module)

    # Probe: <candidate>.py
    py_file = candidate + ".py"
    if py_file in rel_paths:
        return {"path": py_file, "confidence": "INFERRED"}

    # Probe: <candidate>/__init__.py
    init_file = candidate + "/__init__.py"
    if init_file in rel_paths:
        return {"path": init_file, "confidence": "INFERRED"}

    return None


def _rule4_suffix_match(
    module: str,
    rel_paths: set[str],
    suffix_lookup: dict,
    importer: str = "",
    overrides: dict[str, str] | None = None,
) -> dict | None:
    r"""Rule 4: Suffix match (Go, Rust, C#, bare JS specifiers, Ruby).

    Normalize module by replacing :: and . and \ with / Find paths whose
    extension-stripped value ends with normalized suffix on path-segment
    boundary If EXACTLY ONE match, emit with confidence INFERRED
    Otherwise emit nothing (never guess between candidates)
    """
    # Normalize the module
    normalized = module.replace("::", "/").replace(".", "/").replace("\\", "/")
    normalized = normalized.strip("/")  # Strip leading/trailing /

    if not normalized:
        return None

    # Look up in suffix_lookup
    matches = suffix_lookup.get(normalized, [])

    # For Ruby importers, keep only matches ending in .rb
    if importer and language_for(importer, overrides) == "ruby":
        matches = [m for m in matches if m.endswith(".rb")]

    if len(matches) == 1:
        return {"path": matches[0], "confidence": "INFERRED"}

    return None  # Zero or multiple matches -> don't guess


def _build_suffix_lookup(rel_paths: set[str], *, keep_extension: bool = False) -> dict:
    """Precompute suffix lookup for rule 4 efficiency.

    Map from normalized suffix to list of matching paths. A path matches
    if, when its extension is removed (unless keep_extension=True), the
    result ends with the suffix on a path-segment boundary.
    """
    suffix_lookup = {}

    for path in rel_paths:
        # Remove extension unless keep_extension is True
        if keep_extension:
            without_ext = path
        else:
            without_ext = _strip_extension(path)

        # Generate all path-segment suffixes
        parts = without_ext.split("/")
        for i in range(len(parts)):
            suffix = "/".join(parts[i:])
            if suffix not in suffix_lookup:
                suffix_lookup[suffix] = []
            suffix_lookup[suffix].append(path)

    return suffix_lookup


def _strip_extension(path: str) -> str:
    """Remove file extension from path, keeping directory structure."""
    # Split on the last / to separate dir from filename
    if "/" in path:
        dir_part, file_part = path.rsplit("/", 1)
    else:
        dir_part, file_part = "", path

    # Remove extension from filename
    if "." in file_part:
        file_without_ext = file_part.rsplit(".", 1)[0]
    else:
        file_without_ext = file_part

    # Rejoin
    if dir_part:
        return dir_part + "/" + file_without_ext
    else:
        return file_without_ext


_CONTAINER_KINDS = ("class", "interface")
_FUNCTION_KINDS = ("function", "method")
_CALLABLE_KINDS = ("function", "method", "class")
# Kinds whose body holds calls and locals. A call is credited to the
# innermost one around it, so a call in a local's initializer goes to
# the function that holds the local.
BODY_KINDS = frozenset({"function", "method", "component"})
# Languages where same-module files call each other without imports.
_IMPLICIT_SCOPE_LANGUAGES = frozenset(("swift", "kotlin", "csharp", "vb", "sql"))
# A bare call here cannot reach a method of a class it is not inside.
_EXPLICIT_SCOPE_LANGUAGES = frozenset(("python", "javascript", "typescript", "go", "rust"))


def _last_name(name: str) -> str:
    """The last segment of a dotted SQL name: public.users is users.
    A reference and its definition may differ in whether they qualify
    the schema, and a schema is not compared.
    """
    return name.rpartition(".")[2]


def _case_key(name: str, file_path: str) -> str:
    """The lookup key for a name in a file.

    VB names are case-insensitive, so `savecustomer()` finds
    `Sub SaveCustomer`. Other names are exact.
    """
    return name.lower() if language_for(file_path) == "vb" else name


def _hcl_folder_files(symbols_by_file: dict[str, list[dict]]) -> dict[str, set[str]]:
    """The Terraform files of each folder that define any symbol."""
    folders: dict[str, set[str]] = {}
    for path, symbols in symbols_by_file.items():
        if symbols and language_for(path) == "hcl":
            folders.setdefault(posixpath.dirname(path), set()).add(path)
    return folders


def _import_targets(import_edges: list[dict]) -> tuple[dict[str, set], dict[str, set]]:
    """Importer -> the files it imports, and -> those it reaches by an
    EXTRACTED edge. Only an explicit EXTRACTED counts, so a missing
    confidence is not exact. A target reached by two edges is exact if
    either one is.
    """
    targets: dict[str, set] = {}
    exact: dict[str, set] = {}
    for edge in import_edges:
        importer, target = edge.get("importer"), edge.get("target")
        if importer and target:
            targets.setdefault(importer, set()).add(target)
            if edge.get("confidence") == "EXTRACTED":
                exact.setdefault(importer, set()).add(target)
    return targets, exact


def _symbols_by_name(symbols_by_file: dict[str, list[dict]]) -> tuple[dict, dict]:
    """({file: {name: symbols}}, {name: [(file, symbol)]}).

    The second holds the repo-wide owners of each callable name, for the
    implicit-scope languages' last-resort lookup. SQL objects are all
    owners, since a table is referenced the way a function is.
    """
    by_file: dict[str, dict[str, list[dict]]] = {}
    owners: dict[str, list[tuple[str, dict]]] = {}
    for file_path, symbols in symbols_by_file.items():
        in_file = by_file.setdefault(file_path, {})
        is_sql = language_for(file_path) == "sql"
        folds = language_for(file_path) == "vb"
        for symbol in symbols:
            name = symbol.get("name")
            if not name:
                continue
            key = _last_name(name) if is_sql else name
            if folds:
                key = key.lower()
            in_file.setdefault(key, []).append(symbol)
            if is_sql or symbol.get("kind") in _CALLABLE_KINDS:
                owners.setdefault(key, []).append((file_path, symbol))
    return by_file, owners


def resolve_calls(
    calls: dict[str, list[dict]],
    symbols_by_file: dict[str, list[dict]],
    import_edges: list[dict],
    *,
    declared: dict[str, dict[str, list]] | None = None,
    inheritance: list[dict] | None = None,
    unlinked: dict[str, dict[str, set[int]]] | None = None,
    scip: ScipIndex | None = None,
) -> list[dict]:
    """Resolve call sites to the symbols they invoke.

    Returns a sorted list of {"caller_file", "caller_symbol",
    "target_file", "target_symbol", "confidence", "by"}. caller_symbol
    may be None when the call sits at module level. ``by`` says how the
    target was reached: "type" (the receiver's declared type, super, a
    self call through a base), "scope" (same file or class, or the same
    Go package), "import", or "name" (matched by name only, the
    receiver's type unknown).

    ``declared`` holds each file's "types", "go_methods" and
    "go_interfaces" facts (see core.receiver_types); ``inheritance`` is
    what resolve_inheritance returned, resolved once by the caller.
    ``unlinked`` is filled with the calls that may reach a symbol of the
    repo but that MIMRY could not link: {name: {file: lines}}.
    ``scip`` answers, as "scip", for a call that would otherwise have a
    "name" link or none.

    A call with a "receiver" (self, this, cls) prefers a method of the
    class around it, then a method of its bases. A call on a receiver
    of a known type goes to that type's method and never to a bare
    name. A bare call prefers the module-level symbols of its own file,
    then those of an imported file, and only then a method; a method
    never beats a module-level symbol of the same name. In Go it is one
    of the caller's own package.

    Confidence is EXTRACTED for a call resolved within its own file, and
    for a module-level symbol of a file that the caller imports by an
    EXTRACTED import edge. Everything else resolved here is INFERRED:
    a re-export, a heuristic import, a method of an imported file, a
    unique owner in an implicit-scope language, or an implementer of an
    interface.
    """
    results = []

    imports_by_importer, exact_by_importer = _import_targets(import_edges)
    symbols_by_file_and_name, owners_by_name = _symbols_by_name(symbols_by_file)
    methods = _method_ids(symbols_by_file)
    hcl_folders = _hcl_folder_files(symbols_by_file)

    receivers = _Receivers(
        symbols_by_file,
        symbols_by_file_and_name,
        imports_by_importer,
        exact_by_importer,
        declared or {},
        inheritance or [],
        methods,
        owners_by_name,
    )

    def left_out(name: str, path: str, line: int | None) -> None:
        if unlinked is not None and line is not None:
            unlinked.setdefault(name, {}).setdefault(path, set()).add(line)

    def settled(targets: list[dict] | None, path: str, line: int | None, name: str):
        """The targets, or what the SCIP index says when they are a
        guess by name."""
        if scip is None or (targets and any(t["by"] != "name" for t in targets)):
            return targets
        exact = scip.targets(path, line, name)
        return targets if exact is None else exact

    # Process each file's calls
    for file_path, call_list in calls.items():
        # Get symbols in this file
        file_symbols = symbols_by_file.get(file_path, [])
        is_sql = language_for(file_path) == "sql"
        folds = language_for(file_path) == "vb"
        file_classes = [s for s in file_symbols if s.get("kind") in _CONTAINER_KINDS]
        is_go = language_for(file_path) == "go"
        is_explicit = language_for(file_path) in _EXPLICIT_SCOPE_LANGUAGES

        # Get imports from this file
        imported_targets = imports_by_importer.get(file_path, set())
        exact_targets = exact_by_importer.get(file_path, set())
        # Terraform scopes names to a folder: every .tf file beside this
        # one is read as if imported, and by an exact edge.
        is_hcl = language_for(file_path) == "hcl"
        if is_hcl:
            siblings = hcl_folders.get(posixpath.dirname(file_path), set()) - {file_path}
            imported_targets = imported_targets | siblings
            exact_targets = exact_targets | siblings

        # Many calls share a line; the enclosing symbol depends on the
        # line alone.
        caller_at = _enclosing_symbol_of(file_symbols)
        class_at = _enclosing_symbol_of(file_classes)
        caller_by_line: dict[int, dict | None] = {}
        class_by_line: dict[int, dict | None] = {}

        for call in call_list:
            # Step 1: Find the calling symbol and, for calls on a
            # receiver, the class around the call
            call_line = call.get("line")
            caller = None
            enclosing_class = None
            on = call.get("on")
            if call_line is not None:
                if call_line not in caller_by_line:
                    caller_by_line[call_line] = caller_at(call_line)
                caller = caller_by_line[call_line]
                if call_line not in class_by_line:
                    class_by_line[call_line] = class_at(call_line)
                enclosing_class = class_by_line[call_line]

            # Step 2: Generate candidates from the callee name. A
            # Terraform reference is one name, such as var.region, and a
            # SQL reference is looked up by its last name.
            callee_name = call.get("name", "")
            if is_hcl:
                candidates = [callee_name]
            elif is_sql:
                candidates = [_last_name(callee_name)]
            else:
                candidates = _generate_candidates(callee_name)
            if folds:
                candidates = [candidate.lower() for candidate in candidates]

            # A call on a receiver goes by what the receiver is, never
            # by a bare name.
            if on is not None and candidates:
                targets = receivers.resolve(file_path, call, call_line, enclosing_class)
                targets = settled(targets, file_path, call_line, callee_name)
                if targets is None and receivers.is_method_name(callee_name, file_path):
                    left_out(callee_name, file_path, call_line)
                for target_info in targets or ():
                    _append_call(results, file_path, caller, target_info)
                continue

            # Step 3: Resolve candidates (first hit wins)
            target_info = None
            if is_go:
                target_info = receivers.go_function(file_path, callee_name)
                candidates = []
            for candidate in candidates:
                if call.get("receiver"):
                    target_info = receivers.self_method(file_path, enclosing_class, candidate)
                    if target_info:
                        break
                    # A Python self never reaches a bare function.
                    if enclosing_class is not None and language_for(file_path) == "python":
                        guesses = receivers.unknown(file_path, candidate) or ()
                        target_info = next(iter(guesses), None)
                        break
                target_info = _resolve_call_candidate(
                    candidate,
                    file_path,
                    imported_targets,
                    symbols_by_file_and_name,
                    methods,
                    receivers,
                    exact_targets=exact_targets,
                    caller_class=enclosing_class,
                    explicit_scope=is_explicit and not call.get("qualified"),
                )
                if target_info:
                    if call.get("receiver"):
                        target_info = {**target_info, "confidence": "INFERRED", "by": "name"}
                    break
            if target_info is None and candidates:
                target_info = _unique_owner(candidates[0], file_path, owners_by_name)

            targets = settled(
                [target_info] if target_info else None, file_path, call_line, callee_name
            )
            if targets is not None:
                for target_info in targets:
                    _append_call(results, file_path, caller, target_info)
            elif receivers.may_reach(file_path, call, imported_targets):
                left_out(callee_name, file_path, call_line)

    # Sort deterministically by (caller_file, caller_symbol,
    # target_file, target_symbol)
    results.sort(
        key=lambda r: (
            r["caller_file"],
            r["caller_symbol"] or "",
            r["target_file"],
            r["target_symbol"],
        )
    )

    return results


def _append_call(results: list[dict], file_path: str, caller: dict | None, target_info: dict):
    """Record one resolved call, unless a symbol calls itself."""
    caller_symbol = caller.get("name") if caller else None
    caller_symbol_id = caller.get("symbol_id") if caller else None
    target_file = target_info["file"]
    target_symbol = target_info["symbol"]
    # Never emit self-recursion. Two methods of one file can share a
    # name, so the ids decide when both are known.
    target_symbol_id = target_info.get("symbol_id")
    if caller_symbol_id and target_symbol_id:
        if caller_symbol_id == target_symbol_id:
            return
    elif file_path == target_file and caller_symbol == target_symbol:
        return
    results.append(
        {
            "caller_file": file_path,
            "caller_symbol": caller_symbol,
            "caller_symbol_id": caller_symbol_id,
            "target_file": target_file,
            "target_symbol": target_symbol,
            "target_symbol_id": target_symbol_id,
            "confidence": target_info["confidence"],
            "by": target_info["by"],
        }
    )


# Receiver-typed resolution (#686). A call on a receiver goes to the
# method of the receiver's declared type, through that type's bases,
# and for an interface through its implementers. A receiver whose type
# is unknown reaches methods only, never a module-level function.

# How a call reached its target, surest first. Rows and edges carry it
# as resolved_by.
BY_RANK = {"scip": 0, "type": 1, "scope": 2, "import": 3, "route": 4, "name": 5}
_TYPE_KINDS = frozenset(("class", "interface", "type", "enum", "struct", "record"))
_BASE_DEPTH = 5
_REEXPORT_DEPTH = 3
_FANOUT_LIMIT = 5
_CALLED_LIMIT = 20
_BARREL_FILES = frozenset(
    ("__init__.py", "index.ts", "index.tsx", "index.js", "index.jsx", "index.mjs", "index.cjs")
)


def _target(path: str, symbol: dict, confidence: str, by: str) -> dict:
    return {
        "file": path,
        "symbol": symbol.get("name"),
        "symbol_id": symbol.get("symbol_id"),
        "confidence": confidence,
        "by": by,
    }


def _one_per_scope(records: list[dict]) -> dict[tuple, str]:
    """(name, line_start, line_end, field) -> type. A name given two
    types in one scope has the type "", which is unknown. A written type
    counts before what an assigned call may return."""
    seen: dict[tuple, set] = {}
    for record in records:
        key = (record["name"], record["line_start"], record["line_end"], record["field"])
        seen.setdefault(key, set()).add(record["type"])
    for key, types in seen.items():
        types = {t for t in types if not t.endswith("()")} or types
        seen[key] = types
    return {key: next(iter(types)) if len(types) == 1 else "" for key, types in seen.items()}


class _Receivers:
    """What a call on a receiver resolves to: the type its name is
    declared with, the class that type names, and the methods of that
    class through its bases and implementers."""

    def __init__(
        self,
        symbols_by_file,
        symbols_by_file_and_name,
        imports,
        exact,
        declared,
        inheritance,
        methods,
        owners_by_name,
    ):
        self.symbols_by_file_and_name = symbols_by_file_and_name
        self.imports = imports
        self.exact = exact
        self.methods = methods
        self.owners_by_name = owners_by_name
        self.types: dict[str, dict[str, list[dict]]] = {}
        self.owners: dict[str, list[tuple[str, dict]]] = {}
        self.go_packages: dict[str, str] = declared.get("go_package", {})
        self.go_types: dict[tuple, dict[str, list[tuple[str, dict]]]] = {}
        for path, symbols in symbols_by_file.items():
            by_name = self.types.setdefault(path, {})
            for symbol in symbols:
                name = symbol.get("name")
                if name and symbol.get("kind") in _TYPE_KINDS:
                    by_name.setdefault(name, []).append(symbol)
                    self.owners.setdefault(name, []).append((path, symbol))
                    if language_for(path) == "go":
                        in_package = self.go_types.setdefault(self._go_scope(path), {})
                        in_package.setdefault(name, []).append((path, symbol))

        # file -> {function name: [(type it returns, first line)]}
        self.returns: dict[str, dict[str, list[tuple[str, int]]]] = {}
        for path, records in declared.get("returns", {}).items():
            by_function = self.returns.setdefault(path, {})
            for record in records:
                by_function.setdefault(record["name"], []).append(
                    (record["type"], record["line_start"])
                )

        self.locals: dict[str, dict[str, list[tuple]]] = {}
        self.fields: dict[tuple, str] = {}
        for path, records in declared.get("types", {}).items():
            for (name, start, end, field), type_name in _one_per_scope(records).items():
                if field:
                    self.fields[(path, start, end, name)] = type_name
                else:
                    self.locals.setdefault(path, {}).setdefault(name, []).append(
                        (start, end, type_name)
                    )

        # file -> {name an import binds: the module or object it names}
        self.bound: dict[str, dict[str, str]] = {
            path: dict(pairs) for path, pairs in declared.get("bound", {}).items()
        }
        self.go_modules: dict[str, list[str]] = declared.get("go_modules", {})
        self.go_files = _build_go_package_files(set(symbols_by_file))
        # A Go file can have several dot imports.
        self.go_dots = {
            path: [module for name, module in pairs if name == "."]
            for path, pairs in declared.get("bound", {}).items()
        }
        self.abstract: dict[str, list[str]] = declared.get("abstract", {})
        self._class_memo: dict[tuple, tuple | None] = {}

        # What a call form returns, see _called.
        self._called_memo: dict[tuple, tuple[str, object]] = {}
        self._called_depth = 0

        # Go methods sit outside their type: (package, type, name) ->
        # the method's file and symbol. A Go method is a method for the
        # unknown-receiver tier too.
        self.go_methods: dict[tuple, list[tuple[str, dict]]] = {}
        self.go_method_names: dict[tuple, set] = {}
        for path, entries in declared.get("go_methods", {}).items():
            scope = self._go_scope(path)
            by_line = {
                (s.get("name"), s.get("line_start")): s for s in symbols_by_file.get(path, ())
            }
            for entry in entries:
                symbol = by_line.get((entry["name"], entry["line_start"]))
                if symbol is None:
                    continue
                methods.add(id(symbol))
                key = (scope, entry["type"], entry["name"])
                self.go_methods.setdefault(key, []).append((path, symbol))
                self.go_method_names.setdefault((scope, entry["type"]), set()).add(entry["name"])
        self.go_interfaces: dict[tuple, set] = {}
        for path, entries in declared.get("go_interfaces", {}).items():
            for entry in entries:
                key = (self._go_scope(path), entry["name"])
                self.go_interfaces[key] = set(entry["methods"])
        # (package, name) -> the functions and types of a Go package.
        self.go_level: dict[tuple, list[tuple[str, dict]]] = {}
        # The method names of each language.
        self.method_names: dict[str | None, set[str]] = {}
        for path, symbols in symbols_by_file.items():
            language = call_family(path)
            for symbol in symbols:
                name = symbol.get("name")
                if id(symbol) in methods:
                    self.method_names.setdefault(language, set()).add(name)
                elif name and language == "go":
                    key = (self._go_scope(path), name)
                    self.go_level.setdefault(key, []).append((path, symbol))

        # Walks of the class graph, memoized: many calls share a class.
        self._bases_memo: dict[tuple, list] = {}
        self._implementers_memo: dict[tuple, list] = {}
        self.bases: dict[tuple, list[tuple]] = {}
        self.children: dict[tuple, list[tuple]] = {}
        for edge in inheritance:
            child = (edge["child_file"], edge["child_symbol"])
            base = (edge["base_file"], edge["base_symbol"])
            self.bases.setdefault(child, []).append((*base, edge["confidence"]))
            self.children.setdefault(base, []).append((*child, edge["confidence"]))

    def _go_scope(self, path: str) -> tuple[str, str]:
        """The Go package a file belongs to. `package foo_test` beside
        `package foo` is a package of its own."""
        return posixpath.dirname(path), self.go_packages.get(path, "")

    def is_method_name(self, name: str, file: str) -> bool:
        return name in self.method_names.get(call_family(file), ())

    def go_functions(self, file: str, name: str) -> list[dict]:
        """The targets of the bare Go call ``name()``: a function or
        type of the caller's own package, or of a dot import. More than
        one when files define it for different platforms."""
        found: dict[str, list[dict]] = {}
        for path, symbol in self.go_level.get((self._go_scope(file), name), ()):
            if not _hidden_test(file, path):
                found.setdefault(path, []).append(symbol)
        if file in found:
            found = {file: found[file]}
        by = "scope"
        if not found:
            by = "import"
            for module in self.go_dots.get(file, ()):
                for path in self._go_package(module):
                    if self.functions(path, name):
                        found[path] = self.functions(path, name)
        return [
            _target(path, _pick_best_symbol(symbols), "EXTRACTED", by)
            for path, symbols in sorted(found.items())
        ]

    def go_function(self, file: str, name: str) -> dict | None:
        found = self.go_functions(file, name)
        return found[0] if len(found) == 1 else None

    def may_reach(self, file: str, call: dict, imported: set[str]) -> bool:
        """Whether an unresolved bare or self call may still reach a
        symbol of the repo."""
        name = call.get("name", "")
        if call.get("receiver"):
            return self.is_method_name(name, file)
        if language_for(file) == "go":
            return len(self.go_functions(file, name)) > 1
        if language_for(file) in _EXPLICIT_SCOPE_LANGUAGES and not call.get("qualified"):
            # Only an imported class method is left: it is unlinked.
            return any(self._symbols_named(path, name) for path in imported)
        return sum(bool(self.functions(path, name)) for path in imported) > 1

    def _one_type(self, path: str, name: str) -> dict | None:
        found = self.types.get(path, {}).get(name, [])
        return found[0] if len(found) == 1 else None

    def _symbols_named(self, path: str, name: str) -> list[dict]:
        return self.symbols_by_file_and_name.get(path, {}).get(name, [])

    def class_of(self, name: str, file: str) -> tuple[str, dict, str] | None:
        key = (name, file)
        if key not in self._class_memo:
            self._class_memo[key] = self._find_class(name, file)
        return self._class_memo[key]

    def _find_class(self, name: str, file: str) -> tuple[str, dict, str] | None:
        """(file, class, confidence) for the type ``name`` in ``file``.

        The same file, else the one imported file that defines it, else
        the one owner of that name in the language."""
        if "." in name:
            package, name = name.rsplit(".", 1)
            files = self._go_package(self.bound.get(file, {}).get(package, ""))
            found = [(t, s) for t in files for s in self.types.get(t, {}).get(name, [])]
            if len(found) != 1:
                return None
            exact = found[0][0] in self.exact.get(file, ())
            return *found[0], "EXTRACTED" if exact else "INFERRED"
        same = self.types.get(file, {}).get(name, [])
        if len(same) == 1:
            return file, same[0], "EXTRACTED"
        if same:
            return None
        if language_for(file) == "go":
            # A bare name is a type of the package, or a built-in one.
            found = self.go_types.get(self._go_scope(file), {}).get(name, ())
            found = [(t, s) for t, s in found if not _hidden_test(file, t)]
            return (*found[0], "EXTRACTED") if len(found) == 1 else None
        targets = self.imports.get(file, set())
        definers = sorted(t for t in targets if self.types.get(t, {}).get(name))
        if len(definers) == 1:
            path = definers[0]
            symbol = self._one_type(path, name)
            if symbol is None:
                return None
            confidence = "EXTRACTED" if path in self.exact.get(file, ()) else "INFERRED"
            return path, symbol, confidence
        if definers:
            return None
        reached = self._reexported(name, file)
        if len(reached) == 1:
            path = next(iter(reached))
            symbol = self._one_type(path, name)
            return (path, symbol, "INFERRED") if symbol else None
        if reached:
            return None
        owners = [
            (path, symbol)
            for path, symbol in self.owners.get(name, ())
            if language_for(path) == language_for(file)
        ]
        if len(owners) == 1:
            return owners[0][0], owners[0][1], "INFERRED"
        return None

    def _reexported(self, name: str, file: str) -> set[str]:
        """Files defining the type ``name`` behind the barrels ``file``
        imports."""
        return self.behind_barrels(
            self.imports.get(file, ()), lambda t: self.types.get(t, {}).get(name)
        )

    def behind_barrels(self, paths, defines) -> set[str]:
        """Files for which ``defines`` holds, behind the barrel files of
        ``paths``, followed up to _REEXPORT_DEPTH levels."""
        found: set[str] = set()
        seen: set[str] = set()
        frontier = [t for t in sorted(paths) if _is_barrel(t)]
        for _ in range(_REEXPORT_DEPTH):
            next_frontier = []
            for barrel in frontier:
                if barrel in seen:
                    continue
                seen.add(barrel)
                for target in sorted(self.imports.get(barrel, ())):
                    if defines(target):
                        found.add(target)
                    elif _is_barrel(target):
                        next_frontier.append(target)
            frontier = next_frontier
        return found

    def methods_of(self, file: str, cls: dict, name: str) -> list[tuple[str, dict]]:
        """(file, symbol) of the methods named ``name`` in ``cls``."""
        if language_for(file) == "go":
            return self.go_methods.get((self._go_scope(file), cls["name"], name), [])
        return [
            (file, symbol)
            for symbol in self._symbols_named(file, name)
            if id(symbol) in self.methods and _contains(cls, symbol)
        ]

    def _bases_of(self, file: str, cls: dict, confidence: str) -> list[tuple[str, dict, str]]:
        """The classes ``cls`` inherits from, nearest first, as (file,
        class, confidence). Cycle safe, up to _BASE_DEPTH levels."""
        key = (file, cls["name"], cls.get("line_start"), confidence)
        if key not in self._bases_memo:
            self._bases_memo[key] = self._walk_bases(file, cls, confidence)
        return self._bases_memo[key]

    def _walk_bases(self, file: str, cls: dict, confidence: str) -> list[tuple[str, dict, str]]:
        found = []
        seen = {(file, cls["name"])}
        frontier = [(file, cls, confidence)]
        for _ in range(_BASE_DEPTH):
            next_frontier = []
            for path, symbol, level in frontier:
                for base_file, base_name, base_conf in self.bases.get((path, symbol["name"]), ()):
                    if (base_file, base_name) in seen:
                        continue
                    seen.add((base_file, base_name))
                    base = self._one_type(base_file, base_name)
                    if base is None:
                        continue
                    # A base reached by an EXTRACTED import is as sure
                    # as a same-file one.
                    exact_base = base_conf == "EXTRACTED" or base_file in self.exact.get(path, ())
                    link = "EXTRACTED" if level == "EXTRACTED" and exact_base else "INFERRED"
                    found.append((base_file, base, link))
                    next_frontier.append((base_file, base, link))
            frontier = next_frontier
        return found

    def _find_method(self, file, cls, confidence, name, include_own=True):
        """(target, owner file, owner class) of the method ``name`` of
        ``cls``, its own or the first base's, or None."""
        levels = [(file, cls, confidence)] if include_own else []
        levels += self._bases_of(file, cls, confidence)
        for path, owner, level in levels:
            found = self.methods_of(path, owner, name)
            if not found:
                continue
            if len({f for f, _ in found}) != 1:
                return None
            symbol = _pick_best_symbol([s for _, s in found])
            return _target(found[0][0], symbol, level, "type"), path, owner
        return None

    def self_method(self, file, cls, name) -> dict | None:
        """A self, this or cls call: own method first, then a base."""
        if cls is None:
            return None
        own = [s for _, s in self.methods_of(file, cls, name)]
        if own:
            return _target(file, _pick_best_symbol(own), "EXTRACTED", "scope")
        found = self._find_method(file, cls, "EXTRACTED", name, include_own=False)
        return found[0] if found else None

    def _is_interface(self, path: str, cls: dict, name: str) -> bool:
        """An interface, or an abstract class."""
        if language_for(path) == "go":
            key = (self._go_scope(path), cls["name"])
            return name in self.go_interfaces.get(key, ())
        return cls.get("kind") == "interface" or cls["name"] in self.abstract.get(path, ())

    def _implementers(self, path: str, cls: dict) -> list[tuple[str, dict]]:
        """The types that implement ``cls``: its children by inherits,
        nearest first, or for Go every type whose methods include the
        interface's."""
        key = (path, cls["name"], cls.get("line_start"))
        if key not in self._implementers_memo:
            self._implementers_memo[key] = self._walk_implementers(path, cls)
        return self._implementers_memo[key]

    def _walk_implementers(self, path: str, cls: dict) -> list[tuple[str, dict]]:
        if language_for(path) == "go":
            key = (self._go_scope(path), cls["name"])
            wanted = self.go_interfaces.get(key, set())
            if not wanted:
                return []
            out = []
            for (scope, type_name), names in sorted(self.go_method_names.items()):
                if (scope, type_name) == key or not wanted <= names:
                    continue
                types = self.go_types.get(scope, {}).get(type_name, ())
                if len(types) == 1:
                    out.append(types[0])
            return out
        out = []
        seen = {(path, cls["name"])}
        frontier = [(path, cls)]
        for _ in range(_BASE_DEPTH):
            next_frontier = []
            for parent_file, parent in frontier:
                for child_file, child_name, _conf in self.children.get(
                    (parent_file, parent["name"]), ()
                ):
                    if (child_file, child_name) in seen:
                        continue
                    seen.add((child_file, child_name))
                    child = self._one_type(child_file, child_name)
                    if child is not None:
                        out.append((child_file, child))
                        next_frontier.append((child_file, child))
            frontier = next_frontier
        return out

    def typed(
        self, file: str, cls: dict, confidence: str, name: str, caller: str = ""
    ) -> list[dict]:
        """The targets of ``name`` called on a value of class ``cls``.

        An interface links its own method and the same method of each
        implementer. Past _FANOUT_LIMIT implementers it links only the
        interface's method."""
        found = self._find_method(file, cls, confidence, name)
        target, owner_file, owner = found if found else (None, file, cls)
        if not self._is_interface(owner_file, owner, name):
            return [target] if target else []
        targets = [target] if target else []
        fanned = []
        for impl_file, impl in self._implementers(owner_file, owner):
            method = self._find_method(impl_file, impl, "INFERRED", name)
            if method is None or method[0] == target:
                continue
            if caller and _hidden_test(caller, method[0]["file"]):
                continue
            fanned.append({**method[0], "confidence": "INFERRED"})
        if len(fanned) <= _FANOUT_LIMIT:
            targets += fanned
        return targets

    def _var_type(self, name: str, file: str, line, enclosing) -> tuple | None:
        """(type, file, line, class) of the local or field ``name`` at
        ``line``. The last three say where a call form is read.

        The innermost local wins over a field."""
        best = None
        for start, end, type_name in self.locals.get(file, {}).get(name, ()):
            if line is not None and start <= line <= end and (best is None or start > best[0]):
                best = (start, type_name)
        if best is not None:
            return best[1], file, best[0], enclosing
        if enclosing is None:
            return None
        return self._field_of(file, enclosing, name)

    def _field_of(self, file: str, cls: dict, name: str) -> tuple | None:
        """What _var_type returns, for field ``name`` of ``cls`` or of
        a base."""
        levels = [(file, cls)] + [(f, c) for f, c, _ in self._bases_of(file, cls, "EXTRACTED")]
        for path, owner in levels:
            key = (path, owner.get("line_start"), owner.get("line_end"), name)
            if key in self.fields:
                return self.fields[key], path, None, owner
        return None

    def _receiver_class(self, on: str, file: str, line, enclosing) -> tuple[str, object]:
        """What a receiver names.

        ("class", (file, symbol, confidence)) for a type the repo
        defines, ("external", None) for a known type it does not,
        ("unknown", None), or ("module", None) for a module."""
        if on == "?":
            return "unknown", None
        if on.endswith("()"):
            return self._called(on, file, line, enclosing)
        if on.startswith("new "):
            cls = self.class_of(on[4:], file)
            return ("class", cls) if cls else ("external", None)
        if on.startswith("."):
            declared = self._field_of(file, enclosing, on[1:]) if enclosing else None
        elif "." in on:
            if on in self.bound.get(file, {}):
                return "module", None
            head, member = on.split(".", 1)
            state, value = self._receiver_class(head, file, line, enclosing)
            if state != "class":
                return ("unknown" if state == "unknown" else "external"), None
            path, owner, _ = value
            declared = self._field_of(path, owner, member)
        else:
            declared = self._var_type(on, file, line, enclosing)
            if declared is None:
                cls = self.class_of(on, file)
                if cls:
                    return "class", cls
                if on in self.bound.get(file, {}):
                    return "module", None
                return "unknown", None
        if not declared or not declared[0]:
            return "unknown", None
        if declared[0].endswith("()"):
            return self._called(*declared)
        cls = self.class_of(declared[0], declared[1])
        return ("class", cls) if cls else ("external", None)

    def _called(self, form: str, file: str, line, enclosing) -> tuple[str, object]:
        """What the call form ``form`` returns, as _receiver_class says
        it. A name set from itself (`x = x.next()`) is unknown, and so
        is one at the end of a very long run of assignments."""
        key = (form, file, line, enclosing and enclosing.get("line_start"))
        if key in self._called_memo:
            return self._called_memo[key]
        if self._called_depth >= _CALLED_LIMIT:
            return "unknown", None
        self._called_memo[key] = ("unknown", None)
        self._called_depth += 1
        try:
            self._called_memo[key] = self._returned(form, file, line, enclosing)
        finally:
            self._called_depth -= 1
        return self._called_memo[key]

    def _returned(self, form: str, file: str, line, enclosing) -> tuple[str, object]:
        receiver, _, name = form[:-2].rpartition(".")
        if receiver in ("this", "super") and language_for(file) != "go":
            return self._method_return(file, enclosing, name) if enclosing else ("unknown", None)
        if receiver:
            state, value = self._receiver_class(receiver, file, line, enclosing)
            if state == "class":
                return self._method_return(value[0], value[1], name)
            if state != "module":
                return state, None
            targets = self.imported(file, receiver, name)
            if not targets and language_for(file) == "go":
                # Go names its imports exactly, so a package with no
                # files here is a library.
                known = self._go_package(self.bound[file][receiver])
                return ("unknown" if known else "external"), None
        elif language_for(file) == "go":
            targets = self.go_functions(file, name)
        else:
            if enclosing and language_for(file) in ("java", "csharp"):
                own = self._method_return(file, enclosing, name)
                if own[0] != "unknown":
                    return own
            target = _resolve_call_candidate(
                name,
                file,
                self.imports.get(file, set()),
                self.symbols_by_file_and_name,
                self.methods,
                self,
            )
            targets = [target] if target else []
        if len(targets) != 1:
            return "unknown", None
        path = targets[0]["file"]
        symbols = self.functions(path, name) or self._symbols_named(path, name)
        if len(symbols) == 1 and symbols[0].get("kind") in _TYPE_KINDS:
            return "class", (path, symbols[0], "INFERRED")
        return self._return_class({(self._declared_return(path, s), path) for s in symbols})

    def _method_return(self, file: str, cls: dict, name: str) -> tuple[str, object]:
        """What the method ``name`` of ``cls``, or of its first base
        that has one, returns."""
        for path, owner, _ in [(file, cls, ""), *self._bases_of(file, cls, "INFERRED")]:
            start, end = owner.get("line_start") or 0, owner.get("line_end") or 0
            found = {
                (type_name, path)
                for type_name, line in self.returns.get(path, {}).get(name, ())
                if start <= line <= end
            }
            if language_for(path) == "go":
                methods = self.methods_of(path, owner, name)
                found |= {(self._declared_return(p, s), p) for p, s in methods}
            if found:
                return self._return_class(found)
        return "unknown", None

    def _declared_return(self, path: str, symbol: dict) -> str:
        """The type the function ``symbol`` is declared to return."""
        start, end = symbol.get("line_start") or 0, symbol.get("line_end") or 0
        records = self.returns.get(path, {}).get(symbol.get("name"), ())
        inside = [(line, type_name) for type_name, line in records if start <= line <= end]
        return min(inside)[1] if inside else ""

    def _return_class(self, found: set[tuple[str, str]]) -> tuple[str, object]:
        """The class of the one (type, file) in ``found``."""
        type_name, path = next(iter(found)) if len(found) == 1 else ("", "")
        if not type_name:
            return "unknown", None
        cls = self.class_of(type_name, path)
        return ("class", (cls[0], cls[1], "INFERRED")) if cls else ("external", None)

    def imported(self, file: str, on: str, name: str) -> list[dict]:
        """``on.name()`` where an import binds ``on``: a module, or an
        object a module exports. The caller's own file is never the
        answer."""
        source = self.bound[file][on]
        imports = self.imports.get(file, set())
        exact = self.exact.get(file, ())
        modules = [t for t in imports if _module_name(t) == source]
        if language_for(file) == "go":
            modules = self._go_package(source)
        reached = {t for t in modules if self.functions(t, name)}
        direct = bool(reached)
        if modules and not reached:
            reached = self.behind_barrels(modules, lambda t: self.functions(t, name))
        if not modules:
            reached = {t for t in imports if self._symbols_named(t, source)}
            direct = bool(reached)
            reached = reached or self.behind_barrels(
                imports, lambda t: self._symbols_named(t, source)
            )
        if len(reached) != 1:
            return []
        path = next(iter(reached))
        found = self.functions(path, name) if modules else self._symbols_named(path, name)
        if not found:
            return []
        confidence = "EXTRACTED" if direct and path in exact else "INFERRED"
        if not modules:
            # A member of an exported object, as `orders.charge()`. One
            # that is not inside the object is matched by name only.
            holders = self._symbols_named(path, source)
            inside = [s for s in found if any(_contains(h, s) for h in holders)]
            if not inside:
                return [_target(path, found[0], "INFERRED", "name")] if len(found) == 1 else []
            found = inside
        return [_target(path, _pick_best_symbol(found), confidence, "import")]

    def _go_package(self, module: str) -> list[str]:
        """The files of the package at an import path."""
        return [t["path"] for t in _resolve_go(module, self.go_modules, self.go_files)]

    def functions(self, path: str, name: str) -> list[dict]:
        """The symbols named ``name`` outside any class of ``path``."""
        return [s for s in self._symbols_named(path, name) if id(s) not in self.methods]

    def unknown(self, file: str, name: str) -> list[dict] | None:
        """A call whose receiver's type is unknown: a method of the
        caller's file, else of the one imported file that has one, else
        the one owner in an implicit-scope language. Only methods, by
        name, never a module-level function. None when none of these
        picks one."""

        def methods(path: str) -> list[dict]:
            return [s for s in self._symbols_named(path, name) if id(s) in self.methods]

        holders = [file] if methods(file) else []
        holders = holders or [t for t in self.imports.get(file, ()) if methods(t)]
        if not holders:
            owner = _unique_owner(name, file, self.owners_by_name)
            return [owner] if owner else None
        found = methods(holders[0]) if len(holders) == 1 else []
        return [_target(holders[0], found[0], "INFERRED", "name")] if len(found) == 1 else None

    def resolve(self, file: str, call: dict, line, enclosing) -> list[dict] | None:
        """The targets of a call on a receiver, or None when what it is
        called on is unknown."""
        on, name = call["on"], call["name"]
        if on == "super":
            if enclosing is None:
                return []
            found = self._find_method(file, enclosing, "EXTRACTED", name, include_own=False)
            return [found[0]] if found else []
        state, value = self._receiver_class(on, file, line, enclosing)
        if state == "module":
            return self.imported(file, on, name)
        if state == "unknown":
            return self.unknown(file, name)
        targets = self.typed(*value, name, file) if value else []
        return [t for t in targets if not _hidden_test(file, t["file"])]


def _hidden_test(caller: str, path: str) -> bool:
    """Whether ``path`` is a Go test file that ``caller`` cannot see:
    only another test file can."""
    return path.endswith("_test.go") and not caller.endswith("_test.go")


def call_family(path: str) -> str | None:
    """The language of a file, TypeScript and JavaScript as one."""
    language = language_for(path)
    return "typescript" if language in ("tsx", "javascript") else language


def _is_barrel(path: str) -> bool:
    return posixpath.basename(path) in _BARREL_FILES


def _method_ids(symbols_by_file: dict[str, list[dict]]) -> set[int]:
    """ids of the function symbols defined inside a class or interface.

    Grammars give a method the same kind as a free function, so scope
    comes from line containment: a function whose innermost enclosing
    symbol is a class is a method. Spans are sorted outermost first and
    kept on a stack of open ancestors, so this is linear in the symbol
    count.
    ponytail: symbols on one line cannot be told apart by line alone, so
    a minified file may count a function beside a class as its method.
    """
    methods: set[int] = set()
    for file_symbols in symbols_by_file.values():
        spans = [
            s
            for s in file_symbols
            if s.get("line_start") is not None and s.get("line_end") is not None
        ]
        spans.sort(key=lambda s: (s["line_start"], -s["line_end"]))
        stack: list[dict] = []
        for symbol in spans:
            # Ancestors that end before this symbol do not enclose it;
            # the rest of the stack is nested, so one check suffices.
            while stack and stack[-1]["line_end"] < symbol["line_end"]:
                stack.pop()
            if (
                symbol.get("kind") in _FUNCTION_KINDS
                and stack
                and stack[-1].get("kind") in _CONTAINER_KINDS
            ):
                methods.add(id(symbol))
            stack.append(symbol)
    return methods


def _resolve_call_candidate(
    candidate: str,
    caller_file: str,
    imported_targets: set,
    symbols_by_file_and_name: dict,
    methods: set[int],
    receivers: _Receivers,
    exact_targets: set | frozenset = frozenset(),
    caller_class: dict | None = None,
    explicit_scope: bool = False,
) -> dict | None:
    """Resolve a bare name used at a call site, by scope.

    Returns {"file", "symbol", "symbol_id", "confidence", "by"} or None.
    Tiers in order, each one ending the search when it answers:

    1. A module-level symbol of the caller's file. EXTRACTED.
    2. A module-level symbol of exactly one imported file. When no
       imported file defines the name, the barrels among them are
       followed (`from .core import Engine`, an index.ts). The result is
       EXTRACTED only when that file is imported directly and the import
       edge is in exact_targets (an EXTRACTED import). Otherwise
       INFERRED.
    3. A method of the caller's file. EXTRACTED.
    4. A method of exactly one imported file. INFERRED.

    A tier that finds names in two files declines rather than pick one.
    With explicit_scope, tiers 3 and 4 take only a method of
    caller_class, the class the call sits in.
    """

    def named(path: str) -> list[dict]:
        return symbols_by_file_and_name.get(path, {}).get(candidate, [])

    def module_level(path: str) -> list[dict]:
        return [s for s in named(path) if id(s) not in methods]

    local = named(caller_file)
    if module_level(caller_file):
        return _found(caller_file, module_level(caller_file), "EXTRACTED", "scope")
    if explicit_scope:
        local = [s for s in local if caller_class is not None and _contains(caller_class, s)]

    definers = {path for path in imported_targets if module_level(path)}
    direct = bool(definers)
    definers = definers or receivers.behind_barrels(imported_targets, module_level)
    if len(definers) == 1:
        path = next(iter(definers))
        confidence = "EXTRACTED" if direct and path in exact_targets else "INFERRED"
        return _found(path, module_level(path), confidence, "import")
    if len(definers) > 1:
        return None

    if local:
        return _found(caller_file, local, "EXTRACTED", "scope")
    if explicit_scope:
        return None
    method_files = {path for path in imported_targets if named(path)}
    if len(method_files) == 1:
        path = next(iter(method_files))
        return _found(path, named(path), "INFERRED", "import")
    return None


def _module_name(path: str) -> str:
    """The name a file is imported by: its stem, or its folder for
    __init__.py and index files."""
    folder, _, name = path.rpartition("/")
    if name in _BARREL_FILES:
        return folder.rpartition("/")[2]
    return posixpath.splitext(name)[0]


def _found(path: str, symbols: list[dict], confidence: str, by: str) -> dict:
    symbol = _pick_best_symbol(symbols)
    return {
        "file": path,
        "symbol": symbol.get("name"),
        "symbol_id": symbol.get("symbol_id"),
        "confidence": confidence,
        "by": by,
    }


def _contains(outer: dict, inner: dict) -> bool:
    bounds = (outer.get("line_start"), outer.get("line_end"))
    inner_bounds = (inner.get("line_start"), inner.get("line_end"))
    if None in bounds or None in inner_bounds:
        return False
    return bounds[0] <= inner_bounds[0] and inner_bounds[1] <= bounds[1]


def _unique_owner(name: str, caller_file: str, owners_by_name: dict) -> dict | None:
    """The one symbol in the repo with this name, for the implicit-scope
    languages only, so a Swift file can call a function defined in
    another file of its module. Two or more owners is a conflict and
    declines, as resolve_inheritance does.
    """
    language = language_for(caller_file)
    if language not in _IMPLICIT_SCOPE_LANGUAGES:
        return None
    owners = owners_by_name.get(name, [])
    if len(owners) != 1:
        return None
    path, symbol = owners[0]
    if language_for(path) != language:
        return None
    return {
        "file": path,
        "symbol": symbol.get("name", name),
        "symbol_id": symbol.get("symbol_id"),
        "confidence": "INFERRED",
        "by": "name",
    }


def _enclosing_symbol_of(file_symbols: list[dict]) -> Callable[[int], dict | None]:
    """The lookup from a line to the caller of a call on it: the
    innermost body (see BODY_KINDS) spanning it. When no body does, the
    innermost symbol of any kind, so a module-level ``const x = f()``
    still credits ``x``.
    """
    body_at = _innermost_spanning_of([s for s in file_symbols if s.get("kind") in BODY_KINDS])
    symbol_at = _innermost_spanning_of(file_symbols)
    return lambda line: body_at(line) or symbol_at(line)


def _innermost_spanning_of(file_symbols: list[dict]) -> Callable[[int], dict | None]:
    """The lookup from a line to the innermost symbol spanning it
    (largest line_start), with total tie-break.

    Among the symbols sharing the largest line_start, the first in
    symbol_selection_key order wins.
    """
    # Missing bounds cannot enclose anything.
    spanning = [
        symbol
        for symbol in file_symbols
        if symbol.get("line_start") is not None and symbol.get("line_end") is not None
    ]
    # Innermost first, so the first symbol that reaches a line wins.
    spanning.sort(key=lambda symbol: (-symbol["line_start"], symbol_selection_key(symbol)))
    starts = [-symbol["line_start"] for symbol in spanning]

    def innermost(line: int) -> dict | None:
        for index in range(bisect_left(starts, -line), len(spanning)):
            if spanning[index]["line_end"] >= line:
                return spanning[index]
        return None

    return innermost


def _generate_candidates(callee_name: str) -> list[str]:
    """Generate candidate identifiers from a callee name.

    From "SessionRepository().extend_expiry", get ["extend_expiry",
    "SessionRepository"] From "fmt.Println", get ["Println", "fmt"] From
    "renew_login", get ["renew_login"]
    """
    # Split on dots first
    # A selector named by its sigil (`.btn` from `@extend .btn`) is one
    # name, not a member access, so the dot does not split it.
    if callee_name[:1] in (".", "#", "%"):
        return [callee_name]
    parts = callee_name.split(".")

    # Strip call syntax: remove everything from ( onwards in each part
    parts = [p[: p.index("(")] if "(" in p else p for p in parts]

    # Filter out empty parts and strip whitespace
    parts = [p.strip() for p in parts if p.strip()]

    if not parts:
        return []

    # Return: last part first (the actual invoked name), then first part
    # (if different)
    if len(parts) == 1:
        return parts
    else:
        # Last part first, then first part
        candidates = [parts[-1], parts[0]]
        # Remove duplicates while preserving order
        return [c for i, c in enumerate(candidates) if c not in candidates[:i]]


def resolve_inheritance(
    inherits: dict[str, list[dict]],
    symbols_by_file: dict[str, list[dict]],
    import_edges: list[dict],
) -> list[dict]:
    """Resolve `class Bar : BaseThing, IFoo` to the symbols those base
    types name.

    Returns a sorted list of {"child_file", "child_symbol", "base_file",
    "base_symbol", "confidence"}.

    Same resolution order and the same refusal to guess as
    resolve_calls: same file wins, then exactly one imported file,
    otherwise nothing is emitted. In C# the base type usually lives
    behind a namespace `using` rather than a path import, so a large
    share stays unresolved by design rather than being invented.
    """
    imports_by_importer: dict[str, set] = {}
    for edge in import_edges:
        importer = edge.get("importer")
        target = edge.get("target")
        if importer and target:
            imports_by_importer.setdefault(importer, set()).add(target)

    symbols_by_file_and_name: dict[str, dict] = {}
    for file_path, symbols in symbols_by_file.items():
        by_name = symbols_by_file_and_name.setdefault(file_path, {})
        for symbol in symbols:
            name = symbol.get("name")
            if name:
                by_name.setdefault(_case_key(name, file_path), []).append(symbol)

    # Repo-wide index of type names, used only when the import graph
    # cannot answer. C# reaches a base type through `using <namespace>`,
    # not a path import, so path-based resolution finds almost nothing:
    # on a real solution this took inherits edges from 5 to ~507.
    # Restricted to type-like kinds and to names owned by exactly one
    # file, so it resolves rather than guesses -- method names collide
    # constantly, which is why calls deliberately do not get this
    # fallback.
    type_owners: dict[str, set] = {}
    for file_path, symbols in symbols_by_file.items():
        for symbol in symbols:
            # A Perl package is its language's class, but it has the
            # module kind. Elsewhere that kind is only a namespace, so
            # just Perl's module symbols count as type owners.
            is_perl_package = symbol.get("kind") == "module" and symbol.get("language") == "perl"
            if symbol.get("kind") in ("class", "interface", "enum") or is_perl_package:
                name = symbol.get("name")
                if name:
                    # The name as written: a folded key is not it.
                    owner = (file_path, name)
                    type_owners.setdefault(_case_key(name, file_path), set()).add(owner)

    results = []
    for file_path, entries in inherits.items():
        imported_targets = imports_by_importer.get(file_path, set())
        for entry in entries:
            child = entry.get("type")
            base = entry.get("base")
            if not child or not base:
                continue
            key = _case_key(base, file_path)
            target_info = _resolve_candidate(
                key, file_path, imported_targets, symbols_by_file_and_name
            )
            if not target_info:
                owners = type_owners.get(key, ())
                # Exactly one owner is unambiguous. Two or more is a
                # genuine conflict: picking the lexicographically first
                # would invent an edge the source never justified, so
                # decline instead.
                if len(owners) == 1:
                    owner_file, owner_name = next(iter(owners))
                    target_info = {
                        "file": owner_file,
                        "symbol": owner_name,
                        "confidence": "INFERRED",
                    }
            if not target_info:
                continue
            # A type is not its own base; guards a self-edge when a name
            # repeats.
            if file_path == target_info["file"] and child == target_info["symbol"]:
                continue
            results.append(
                {
                    "child_file": file_path,
                    "child_symbol": child,
                    "base_file": target_info["file"],
                    "base_symbol": target_info["symbol"],
                    "confidence": target_info["confidence"],
                }
            )

    results.sort(
        key=lambda r: (r["child_file"], r["child_symbol"], r["base_file"], r["base_symbol"])
    )
    return results


def _resolve_candidate(
    candidate: str,
    caller_file: str,
    imported_targets: set,
    symbols_by_file_and_name: dict,
) -> dict | None:
    """Resolve a candidate identifier.

    Returns {"file": str, "symbol": str, "confidence": str} or None.

    Rules:
    1. Same file -> confidence EXTRACTED
    2. Exactly one imported file defines it -> confidence INFERRED
    3. Otherwise -> None (ambiguous or not found)
    """

    # Rule 1: Same file
    file_symbols = symbols_by_file_and_name.get(caller_file, {})
    if candidate in file_symbols:
        symbol = _pick_best_symbol(file_symbols[candidate])
        return {
            "file": caller_file,
            "symbol": symbol.get("name"),
            "symbol_id": symbol.get("symbol_id"),
            "confidence": "EXTRACTED",
        }

    # Rule 2: Imported files
    # Try to find the candidate in imported files (but only one file)
    found_files = []
    for imported_file in imported_targets:
        imported_symbols = symbols_by_file_and_name.get(imported_file, {})
        if candidate in imported_symbols:
            found_files.append(imported_file)

    # If found in exactly one imported file, resolve it
    if len(found_files) == 1:
        imported_file = found_files[0]
        imported_symbols = symbols_by_file_and_name[imported_file]
        symbol = _pick_best_symbol(imported_symbols[candidate])
        return {
            "file": imported_file,
            "symbol": symbol.get("name"),
            "symbol_id": symbol.get("symbol_id"),
            "confidence": "INFERRED",
        }
    elif len(found_files) > 1:
        # Ambiguous: more than one file exports this name and nothing in
        # the source picks between them. Declining is the contract;
        # selecting the first sorted path would hide the conflict behind
        # a stable-looking answer.
        return None

    # Found in no imported file.
    return None


def _pick_best_symbol(symbol_list: list[dict]) -> dict:
    """Pick the best symbol when multiple symbols have the same name.

    Uses symbol_selection_key for a total order that never depends on
    input order.
    """
    return min(symbol_list, key=symbol_selection_key)


def resolve_doc_links(doc_links: dict[str, list[str]], rel_paths: set[str]) -> list[dict]:
    """Resolve markdown link targets to repo files.

    Returns sorted [{"source": rel_path, "target": rel_path,
    "confidence": str}].
    """
    results = []

    for source, targets in doc_links.items():
        for target in targets:
            result = _resolve_doc_link(source, target, rel_paths)
            if result:
                resolved, confidence = result
                results.append(
                    {
                        "source": source,
                        "target": resolved,
                        "confidence": confidence,
                    }
                )

    # Remove self-loops
    results = [r for r in results if r["source"] != r["target"]]

    # Sort deterministically
    results.sort(key=lambda r: (r["source"], r["target"]))
    return results


def _resolve_doc_link(source: str, target: str, rel_paths: set[str]) -> tuple[str, str] | None:
    """Resolve a single markdown link target.

    Returns (resolved_path, confidence) or None if unresolvable.
    """
    # Rule 1: Absolute path (starts with /)
    if target.startswith("/"):
        candidate = target.lstrip("/")
        if candidate in rel_paths:
            return (candidate, "EXTRACTED")
        # Continue to other rules if exact match not found
        target = candidate

    # Rule 2: Relative path - join against source's directory
    source_dir = posixpath.dirname(source)
    candidate = posixpath.normpath(posixpath.join(source_dir, target))
    if candidate in rel_paths:
        return (candidate, "EXTRACTED")

    # Rule 3: Bare basename - unique match in rel_paths (handles
    # wiki-link matching wiki-link.md)
    if "/" not in target:
        basename_matches = []
        target_lower = target.lower()
        for path in rel_paths:
            path_basename = posixpath.basename(path)
            path_basename_lower = path_basename.lower()
            # Check exact match or match without extension
            if path_basename_lower == target_lower:
                basename_matches.append(path)
            elif path_basename_lower.rsplit(".", 1)[0] == target_lower:
                basename_matches.append(path)

        if len(basename_matches) == 1:
            return (basename_matches[0], "INFERRED")
        elif len(basename_matches) > 1:
            # Multiple matches; pick the one with earliest sorted path
            return (sorted(basename_matches)[0], "INFERRED")

    return None


def resolve_table_refs(
    table_refs: dict[str, list[str]], table_symbols: dict[str, list[tuple[str, str]]]
) -> list[dict]:
    """Link files that query a table to the file whose schema defines
    it.

    table_symbols maps a lowercased table name to [(rel_path,
    symbol_id), ...]. Returns sorted [{"source": rel_path,
    "target_file": rel_path,
                     "target_symbol_id": str, "confidence": str}].
    """
    results = []

    for source, tables in table_refs.items():
        for table in tables:
            # Look up the lowercased table name
            definitions = table_symbols.get(table.lower(), [])

            # Only emit if exactly one file defines the table
            if len(definitions) == 1:
                target_file, symbol_id = definitions[0]
                # Never emit edge from file to itself
                if source != target_file:
                    results.append(
                        {
                            "source": source,
                            "target_file": target_file,
                            "target_symbol_id": symbol_id,
                            "confidence": "INFERRED",
                        }
                    )
            elif len(definitions) > 1:
                # Multiple definitions; pick the one with earliest
                # sorted path and symbol_id
                sorted_defs = sorted(definitions, key=lambda d: (d[0], d[1]))
                target_file, symbol_id = sorted_defs[0]
                # Never emit edge from file to itself
                if source != target_file:
                    results.append(
                        {
                            "source": source,
                            "target_file": target_file,
                            "target_symbol_id": symbol_id,
                            "confidence": "INFERRED",
                        }
                    )

    # Sort deterministically
    results.sort(key=lambda r: (r["source"], r["target_file"], r["target_symbol_id"]))
    return results


def resolve_sql_literal_refs(
    literal_refs: dict[str, list[str]], routine_symbols: dict[str, list[tuple[str, str]]]
) -> list[dict]:
    """Link files whose string literals name a view or routine (#641).

    A literal is a weak signal (`"name"` is any string), so it links
    only on an exact name and only when one symbol defines it.
    routine_symbols holds views and functions, never tables. The
    return shape is that of resolve_table_refs.
    """
    results = []
    for source, names in literal_refs.items():
        for name in names:
            definitions = routine_symbols.get(name, [])
            if len(definitions) == 1:
                target_file, symbol_id = definitions[0]
                if source != target_file:
                    results.append(
                        {
                            "source": source,
                            "target_file": target_file,
                            "target_symbol_id": symbol_id,
                            "confidence": "INFERRED",
                        }
                    )
    results.sort(key=lambda r: (r["source"], r["target_file"], r["target_symbol_id"]))
    return results
