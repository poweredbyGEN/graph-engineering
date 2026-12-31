"""Per-test coverage map for PR test selection, shared by every Python repo (R-CORE-CI-MAPPING-ALL-REPOS).

Why: most modules reach a repo's core module through imports, so a static import graph selects nearly every test for
any source change. The nightly run instead records which pytest nodes executed each function, and PR CI selects only
the tests that ran the functions a diff touches.

One owner (R-CORE one path per capability): this file is the only Python implementation. A repo fetches it at a pinned
commit into .ci-bin/ (scripts/ci/ensure_fetch_pinned.sh or its raw-file fetch) and commits only its settings file,
scripts/ci/coverage-map.json; repo differences go into `Settings`, never into a copy of this file.

Contract:
- Nightly: `PYTHONPATH=.ci-bin pytest -p ci_coverage_map`. Each test's setup/call runs under the coverage context
  "<pytest nodeid>". Code run by session, module, class or package fixtures and at import time is recorded with no
  test context and marked SHARED, because its effect reaches every test that uses the fixture or module. `build`
  writes this shard's partial map, also when tests failed: a failing test still executed its code. `publish` uploads
  it to the Gitea generic package GEN/<package>/<pipeline>/shard-<k>.json.gz with per-node setup, call and teardown
  seconds for shard packing and slow-test reports.
- PR: `fetch` downloads every shard of the newest complete nightly and merges them into .ci-coverage-map.json.
  A missing or incomplete map fails with a typed error; selection never guesses.
- Shards: `split K N` packs test files or nodes by the map's times, so the balance follows every nightly.
- Selection, per changed source file: changed lines map to the innermost enclosing function (by qualified name, so
  line drift since the nightly does not matter). Declarations follow references to measured blocks or direct tests.
  Executable import-time effects use static import edges. A function that existed at the map's commit but no test
  executed selects nothing.
"""

from __future__ import annotations

import argparse
import ast
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import difflib
import functools
import gzip
import http.client
import json
import math
import os
from pathlib import Path
import re
import time
import subprocess
import sys
import tempfile
from typing import NamedTuple
import urllib.error
import urllib.request
import zlib

# Every caller runs from its repository root: this file lives in .ci-bin/, so its own location says nothing.
REPO_ROOT = Path.cwd().resolve()
SETTINGS_PATH = REPO_ROOT / "scripts/ci/coverage-map.json"
MAP_PATH = REPO_ROOT / ".ci-coverage-map.json"
SHARED = -1
WHOLE_FILE = "::*"  # a recording context only: `build` writes the tests of that file instead
# Marks a module whose import-time state a change can alter; its own measured blocks stand for its behaviour.
MODULE_STATE = "<module state>"
SCHEMA_VERSION = 2
FORGE = "https://git.gen.pro/api"
# A run reads only maps whose first shard was uploaded this long before the run began. All shards of one run must read
# the same map: if a nightly finished publishing between two shards' downloads, they would split different selections
# and a selected test could belong to no shard.
MAP_SETTLE_SECONDS = 3 * 3600
_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


class CoverageMapError(ValueError):
    """Typed refusal: the map is missing, incomplete or unreadable."""


def _fail(code: str, detail: str) -> None:
    raise CoverageMapError(f"{code}: {detail}")


class Settings(NamedTuple):
    """scripts/ci/coverage-map.json: everything that differs between repositories."""

    package: str  # Gitea generic package under GEN, e.g. "gen-mcp-server-coverage"
    sources: dict[str, str]  # source directory -> import name, e.g. {"src/gen_mcp_server": "gen_mcp_server"}
    tests: tuple[str, ...]  # test roots, e.g. ("tests", "contracts/tests")
    # Optional: a module that runs a directory's own files (not its subdirectories) inside its namespace,
    # {"src/app/server.py": "src/app/parts"}. They read each other's names, and whatever any of them imports, without
    # an import of their own.
    shared: dict[str, str] = {}

    def host(self, rel: str) -> str:
        """The module whose namespace this file's names live in: itself, except for the parts of a shared module."""
        return next((host for host, parts in self.shared.items() if rel.rpartition("/")[0] == parts), rel)

    def source_module(self, rel: str) -> str | None:
        """Import name of one measured source file, or None when the path is not measured source."""
        for directory, module in self.sources.items():
            if rel.startswith(directory + "/") and rel.endswith(".py"):
                rest = rel[len(directory) + 1 : -3].replace("/", ".")
                return f"{module}.{rest}".removesuffix(".__init__")
        return None

    def is_own(self, module: str | None) -> bool:
        return any(f"{module}.".startswith(f"{own}.") for own in self.sources.values())

    def is_test(self, rel: str) -> bool:
        return any(rel.startswith(root + "/") for root in self.tests)

    @property
    def package_url(self) -> str:
        return f"{FORGE}/packages/GEN/generic/{self.package}"


@functools.lru_cache(maxsize=1)
def settings() -> Settings:
    try:
        value = json.loads(SETTINGS_PATH.read_text())
    except FileNotFoundError:
        _fail("CI_COVERAGE_SETTINGS_REQUIRED", str(SETTINGS_PATH))
    except (OSError, ValueError):
        _fail("CI_COVERAGE_SETTINGS_INVALID", str(SETTINGS_PATH))
    if (
        not isinstance(value, dict)
        or value.keys() - {"shared"} != {"package", "sources", "tests"}
        or not isinstance(value.get("shared", {}), dict)
        or not isinstance(value["sources"], dict)
        or not isinstance(value["tests"], list)
        or not value["sources"]
        or not value["tests"]
        or not all(
            isinstance(name, str) and re.fullmatch(r"[\w.-]+(/[\w.-]+)*", name) and ".." not in name
            for name in [value["package"], *value["sources"], *value["sources"].values(), *value["tests"],
                         *value.get("shared", {}), *value.get("shared", {}).values()]
        )
    ):
        _fail("CI_COVERAGE_SETTINGS_INVALID", "expected package, sources {directory: module} and tests [directory]")
    return Settings(value["package"], value["sources"], tuple(value["tests"]), value.get("shared", {}))


# ---------------------------------------------------------------- functions


@functools.lru_cache(maxsize=4096)
def function_spans(source: str) -> list[tuple[int, int, str]]:
    """Return each function's decorator-to-body span and qualified name."""
    funcs: list[tuple[int, int, str]] = []

    def visit(body: list[ast.stmt], prefix: str) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                first = min([node.lineno, *(d.lineno for d in node.decorator_list)])
                name = prefix + node.name
                funcs.append((first, node.end_lineno or node.lineno, name))
                visit(node.body, f"{name}.<locals>.")
            elif isinstance(node, ast.ClassDef):
                visit(node.body, f"{prefix}{node.name}.")

    visit(_tree(source).body, "")
    return funcs


def _innermost(funcs: list[tuple[int, int, str]], line: int) -> str | None:
    best = None
    for first, last, name in funcs:
        if first <= line <= last and (best is None or first >= best[0]):
            best = (first, name)
    return best[1] if best else None


class Selection(NamedTuple):
    tests: set[str]
    declarations: bool
    shared_only: bool
    static_paths: frozenset[str] = frozenset()


@functools.lru_cache(maxsize=None)
def _load_names(node: ast.AST) -> frozenset[str]:
    # Trees are parsed once (`_tree`) and never changed, and one selection asks about the same statements many times.
    return frozenset(
        child.id
        for child in ast.walk(node)
        if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Load)
    )


def _literal_maps(tree: ast.Module) -> set[str]:
    maps: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and (
            isinstance(node.value, ast.Dict)
            or isinstance(node.value, ast.Name)
            and node.value.id in maps
        ):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            maps.update(target.id for target in targets if isinstance(target, ast.Name))
    return maps


# Declarative syntax: importing the module defines a name and does nothing else, so a change here can reach a test only
# through a reader of that name. Anything not listed can run code at import and keeps every importer. Extend these sets
# only with constructs that have no effect beyond their own binding.
_VALUE_CONSTRUCTORS = {
    "re.compile",
    "Field",
    "ConfigDict",
    "frozenset",
    "MappingProxyType",
    "TypeAdapter",
    "AfterValidator",
    "logging.getLogger",
    "TypeVar",
    "ParamSpec",
    "set",
    "tuple",
    "dict",
    "list",
    "sorted",
    "len",
}
# Methods that only read their object and return a new value. Extend this only with a method that no class uses to store,
# register or run something.
_READING_METHODS = {"items", "keys", "values", "strip", "lstrip", "rstrip"}
_CLASS_DECORATORS = {"dataclass", "dataclasses.dataclass"}
_FUNCTION_DECORATORS = {
    "classmethod",
    "staticmethod",
    "property",
    "field_validator",
    "model_validator",
    "field_serializer",
    "model_serializer",
    "contextmanager",
    "asynccontextmanager",
}
# Outside packages whose import only defines things. Any other newly imported package keeps every importer: whether some
# other file loads it already cannot be told from the text, because that file may be new too or rarely loaded itself.
_DECLARATIVE_PACKAGES = {"pydantic", "pydantic_core", "asyncpg", "gen_contracts", "mcp", "httpx"}


def _decorator_name(node: ast.expr) -> str:
    return ast.unparse(node.func if isinstance(node, ast.Call) else node)


def _plain_class(node: ast.ClassDef) -> bool:
    return (
        all(_decorator_name(d) in _CLASS_DECORATORS for d in node.decorator_list)
        # `total` only tells TypedDict which keys are required; any other keyword is an argument to someone's code.
        and all(
            keyword.arg == "total" and any(_decorator_name(base) == "TypedDict" for base in node.bases)
            for keyword in node.keywords
        )
        and not any(isinstance(base, ast.Call) for base in node.bases)
    )


def _builds_a_value(call: ast.Call) -> bool:
    """A value constructor or reading method that is not handed a function: `sorted(x, key=register)` can do anything."""
    known = ast.unparse(call.func) in _VALUE_CONSTRUCTORS or (
        isinstance(call.func, ast.Attribute) and call.func.attr in _READING_METHODS
    )
    return known and not any(keyword.arg in ("key", None) for keyword in call.keywords)


def _assignment_names(
    node: ast.Assign | ast.AnnAssign | ast.AugAssign,
    literal_maps: set[str],
) -> set[str] | None:
    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
    # A literal unpack neither invokes a producer nor mutates a shared object.
    if (
        len(targets) == 1
        and isinstance(targets[0], (ast.Tuple, ast.List))
        and isinstance(node.value, (ast.Tuple, ast.List))
        and len(targets[0].elts) == len(node.value.elts)
    ):
        targets = targets[0].elts
    if any(not isinstance(target, ast.Name) for target in targets):
        return None
    # Known value constructors do not publish state at import. Reading an
    # immutable map for a derived declaration is equally local to the binding.
    for child in ast.walk(node.value) if node.value is not None else ():
        if (
            isinstance(child, ast.Call)
            and not _builds_a_value(child)
            # A method of a string literal ("a b".split()) reads nothing but the literal.
            and not (
                isinstance(child.func, ast.Attribute)
                and isinstance(child.func.value, ast.Constant)
            )
            and not (
                isinstance(child.func, ast.Attribute)
                and isinstance(child.func.value, ast.Name)
                and child.func.value.id in literal_maps
                and child.func.attr in {"items", "keys", "values"}
                and not child.args
                and not child.keywords
            )
        ):
            return None
        if isinstance(child, (ast.NamedExpr, ast.Await, ast.Yield, ast.YieldFrom)):
            return None
    return {target.id for target in targets}


def _typing_only(node: ast.stmt | None) -> bool:
    """A block that only a type checker reads: `if TYPE_CHECKING:` with no else. It never runs."""
    return (
        isinstance(node, ast.If)
        and ast.unparse(node.test) in {"TYPE_CHECKING", "typing.TYPE_CHECKING"}
        and not node.orelse
    )


def _bound_names(source: str, statement: ast.stmt | None) -> set[str] | None:
    """The name a declarative class binds, or None for a statement that can do anything else while it loads."""
    if not isinstance(statement, ast.ClassDef) or not _plain_class(statement):
        return None
    lines = set(range(statement.lineno, (statement.end_lineno or statement.lineno) + 1))
    return {statement.name} if _declaration_lines(source, lines) is not None else None


def _import_sources(tree: ast.AST) -> set[str]:
    return {
        owner
        for node in ast.walk(tree)
        for owner in (
            [alias.name for alias in node.names]
            if isinstance(node, ast.Import)
            else ["." * node.level + (node.module or "")]
            if isinstance(node, ast.ImportFrom)
            else []
        )
    }


def _declaration_lines(
    source: str,
    lines: set[int],
    stable_imports: set[str] | None = None,
) -> set[str] | None:
    """Return touched bindings, or None for executable module/class statements."""
    bindings: set[str] = set()
    tree = _tree(source)
    literal_maps = _literal_maps(tree)
    loaded = _load_names(tree)

    def visit(body: list[ast.stmt], prefix: str = "") -> bool:
        for index, node in enumerate(body):
            first = min(
                [node.lineno, *(d.lineno for d in getattr(node, "decorator_list", []))]
            )
            touched = lines.intersection(range(first, (node.end_lineno or first) + 1))
            if not touched:
                continue
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                body_line = node.body[0].lineno
                if min(touched) < body_line or node.lineno == body_line:
                    if any(
                        _decorator_name(d) not in _FUNCTION_DECORATORS
                        for d in node.decorator_list
                    ) or any(
                        isinstance(child, ast.Call) and not _builds_a_value(child)
                        for expression in [node.args, node.returns]
                        if expression is not None
                        for child in ast.walk(expression)
                    ):
                        return False
            elif isinstance(node, ast.ClassDef):
                if min(touched) < node.body[0].lineno:
                    if not _plain_class(node):
                        return False
                    bindings.add(prefix + node.name)
                if not visit(node.body, f"{prefix}{node.name}."):
                    return False
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                if any(alias.name == "*" for alias in node.names):
                    return False
                # Follow named imports of our own modules as bindings, by their short or their full name. Side-effect-only
                # or unclassified third-party imports still own module initialization.
                local = (
                    isinstance(node, ast.ImportFrom)
                    and (node.level > 0 or settings().is_own(node.module))
                    and all(
                        (alias.asname or alias.name) in loaded for alias in node.names
                    )
                )
                if (
                    stable_imports is not None
                    and not local
                    and any(
                        owner not in stable_imports
                        and owner.split(".")[0] not in sys.stdlib_module_names
                        and owner.split(".")[0] not in _DECLARATIVE_PACKAGES
                        for owner in _import_sources(node)
                    )
                ):
                    return False
                bindings.update(
                    prefix + (alias.asname or alias.name.partition(".")[0])
                    for alias in node.names
                    if alias.lineno in touched
                )
            elif isinstance(node, ast.AugAssign):
                # A constant assembled with += is still a declaration. A
                # mutable target or an unknown operator can execute code.
                if not (
                    isinstance(node.target, ast.Name)
                    and isinstance(node.op, (ast.Add, ast.BitOr))
                    and any(
                        isinstance(item, (ast.Assign, ast.AnnAssign))
                        and node.target.id
                        in (_assignment_names(item, literal_maps) or ())
                        and isinstance(item.value, ast.Constant)
                        and isinstance(item.value.value, (str, bytes, int))
                        for item in body[:index]
                    )
                    and _assignment_names(node, literal_maps)
                ):
                    return False
                bindings.add(prefix + node.target.id)
            elif isinstance(node, ast.Assert):
                # Schema consistency assertions consume the named declarations
                # they check. Arbitrary calls in an assert are import effects.
                names = _load_names(node.test)
                if not (
                    isinstance(node.test, ast.Compare)
                    and node.test.ops
                    and all(isinstance(op, ast.Eq) for op in node.test.ops)
                    and "get_args" in names
                ):
                    return False
                if any(
                    isinstance(child, ast.Call)
                    and ast.unparse(child.func)
                    not in {"set", "get_args"}
                    | {f"{name}.values" for name in literal_maps}
                    for child in ast.walk(node.test)
                ):
                    return False
                bindings.update(prefix + name for name in names - {"set", "get_args"})
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = _assignment_names(node, literal_maps)
                if targets is None:
                    return False
                bindings.update(prefix + name for name in targets)
            elif _typing_only(node):
                continue
            elif not (
                index == 0
                and isinstance(node, ast.Expr)
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
            ):
                return False
        return True

    return bindings if visit(tree.body) else None


class _Reads(NamedTuple):
    """What one file imports and loads, in source-tree order, so that every question about the file walks it once."""

    imports: list[ast.Import | ast.ImportFrom]
    # Position in the walk, the loading node, the name it starts from (None for a call result) and its attributes.
    by_root: dict[str, list[tuple[int, ast.expr, str | None, list[str]]]]
    by_member: dict[str, list[tuple[int, ast.expr, str | None, list[str]]]]


@functools.lru_cache(maxsize=4096)
def _reads(source: str) -> _Reads:
    found = _Reads([], {}, {})
    for index, node in enumerate(ast.walk(_tree(source))):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            found.imports.append(node)
        if not isinstance(node, (ast.Name, ast.Attribute)) or not isinstance(node.ctx, ast.Load):
            continue
        parts: list[str] = []
        root: ast.expr = node
        while isinstance(root, ast.Attribute):
            parts.append(root.attr)
            root = root.value
        parts.reverse()
        start = root.id if isinstance(root, ast.Name) else None
        entry = (index, node, start, parts)
        if start is not None:
            found.by_root.setdefault(start, []).append(entry)
        if isinstance(node, ast.Attribute):
            found.by_member.setdefault(node.attr, []).append(entry)
    return found


def _import_aliases(path: str, reads: _Reads, module: str, bindings: set[str]) -> dict[str, str]:
    """The names this file's imports give to the module ("") or to one of its changed names."""
    host = settings().host(path)
    consumer = settings().source_module(host) or path.removesuffix(".py").replace("/", ".").removesuffix(".__init__")
    package = consumer if host.endswith("/__init__.py") else consumer.rpartition(".")[0]
    changed = {name.split(".", 1)[0] for name in bindings}
    aliases = {}
    for node in reads.imports:
        if isinstance(node, ast.Import):
            aliases.update({alias.asname or alias.name: "" for alias in node.names if alias.name == module})
            continue
        owner = node.module
        if node.level:
            parts = package.split(".")
            owner = ".".join(parts[: len(parts) - node.level + 1] + ([node.module] if node.module else []))
        for alias in node.names:
            if owner == module and alias.name in changed:
                aliases[alias.asname or alias.name] = alias.name
            if f"{owner}.{alias.name}" == module:
                aliases[alias.asname or alias.name] = ""
    return aliases


def _readers(
    ref: str,
    rel: str,
    bindings: set[str],
    visited: set[tuple[str, frozenset[str]]] | None = None,
) -> dict[str, set[str]] | None:
    """Resolve declaration references to measured function blocks or direct tests."""
    if visited is None:
        visited = set()
    key = (rel, frozenset(bindings))
    if key in visited:
        return {}
    visited.add(key)
    home = settings().host(rel)
    module = settings().source_module(home)
    if module is None:
        _fail("CI_COVERAGE_UNMAPPED_DECLARATION", f"{rel} is not a measured source")
    sources = _sources(ref)
    if rel not in sources:
        _fail("CI_COVERAGE_UNMAPPED_DECLARATION", f"{ref}:{rel}")
    source, _ = sources[rel]
    # Follow aliases and computed values as declarations themselves. Their
    # readers, including import aliases in other files, own the original change.
    derived = []
    tree = _tree(source)
    literal_maps = _literal_maps(tree)
    for stmt in tree.body:
        if isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = (
                _declaration_lines(source, {stmt.lineno})
                if isinstance(stmt, ast.AugAssign)
                else _assignment_names(stmt, literal_maps)
            )
            if targets:
                derived.append(
                    (targets, _load_names(stmt), stmt.lineno, stmt.end_lineno)
                )
        elif isinstance(stmt, ast.ClassDef) and _plain_class(stmt):
            # The class name also owns declaration references inside its schema.
            if (
                _declaration_lines(
                    source,
                    set(range(stmt.lineno, (stmt.end_lineno or stmt.lineno) + 1)),
                )
                is not None
            ):
                # Method-body references lead to the measured method.
                # Only references evaluated when defining a class bind the class.
                refs = set().union(
                    *(
                        _load_names(part)
                        for part in [*stmt.bases, *stmt.body]
                        if not isinstance(part, (ast.FunctionDef, ast.AsyncFunctionDef))
                    )
                )
                derived.append(({stmt.name}, refs, stmt.lineno, stmt.end_lineno))
    bindings = set(bindings)
    while True:
        additional = {
            name
            for targets, refs, _, _ in derived
            if bindings & refs
            for name in targets
        }
        if additional <= bindings:
            break
        bindings.update(additional)
    names = {name.rsplit(".", 1)[-1] for name in bindings}
    readers: dict[str, set[str]] = {}
    members = {binding.rsplit(".", 1)[1] for binding in bindings if "." in binding}
    if home in settings().shared:
        # Such a module is also reached without an import (`sys.modules[...]`), so any `.name` may be this one.
        members |= names
    # A common name matches hundreds of files that cannot mean this one: without an import that names the module, and
    # without a changed member name, no line of theirs reads it. Only a package can be imported without its own name
    # (`from . import value`).
    mentions = {module.rpartition(".")[2], *members}
    is_package = rel.endswith("/__init__.py")
    # Files that run in one namespace see what any of them imports, whichever runs first: a function reads it later.
    inherited: dict[str, dict[str, str]] = {host: {} for host in settings().shared}
    for path, (source, words) in sources.items() if inherited else ():
        host = settings().host(path)
        if host in inherited and (is_package or not mentions.isdisjoint(words)):
            inherited[host].update(_import_aliases(path, _reads(source), module, bindings))
    for path, (source, words) in sources.items():
        host = settings().host(path)
        if names.isdisjoint(words) and not inherited.get(host):
            continue
        if host != home and not is_package and mentions.isdisjoint(words) and not inherited.get(host):
            continue
        tree = _tree(source)
        reads = _reads(source)
        aliases = (
            {name: name for name in bindings if "." not in name} if host == home else dict(inherited.get(host, {}))
        )
        own = _import_aliases(path, reads, module, bindings)
        aliases.update(own)
        if host != home and settings().source_module(path) is not None:
            # An imported name is also a name of the importing module, and others read it from there.
            passed = {
                alias + binding.removeprefix(name)
                for alias, name in own.items()
                if name
                for binding in bindings
                if binding == name or binding.startswith(name + ".")
            }
            consumers = _readers(ref, path, passed, visited) if passed else {}
            if consumers is None:
                return None
            for target, read_blocks in consumers.items():
                readers.setdefault(target, set()).update(read_blocks)
        starts = set(aliases)
        if module in aliases:
            starts.update(reads.by_root)  # `import a.b.module` is read as a.b.module.name
        candidates = {
            entry[0]: entry
            for table, keys in ((reads.by_root, starts), (reads.by_member, members))
            for key in keys
            for entry in table.get(key, ())
        }
        if not candidates:
            continue
        spans = function_spans(source)
        top = {
            line: stmt
            for stmt in tree.body
            for line in range(stmt.lineno, (stmt.end_lineno or stmt.lineno) + 1)
        }
        for _, node, start, parts in (candidates[index] for index in sorted(candidates)):
            name = (
                ".".join(filter(None, (aliases[start], *parts)))
                if start in aliases
                else ""
            )
            if start is not None and module in aliases:
                dotted = ".".join((start, *parts))
                if dotted.startswith(module + "."):
                    name = dotted.removeprefix(module + ".")
            # Instance member references need no module import at the call site.
            member = isinstance(node, ast.Attribute) and node.attr in members
            if name not in bindings and not member:
                continue
            if settings().is_test(path):
                # Test-only helpers are followed to their test importers by the
                # same static graph used for newly added production modules.
                readers.setdefault(path, set())
                continue
            block = _innermost(spans, node.lineno)
            if block is not None and node.lineno in _header_lines(source) and _declaration_lines(source, {node.lineno}) is None:
                # A decorator that runs code reads the annotations and defaults of its function while the module loads.
                return None
            if block is None:
                if path == rel and any(
                    targets <= bindings and first <= node.lineno <= last
                    for targets, _, first, last in derived
                ):
                    continue
                statement = top.get(node.lineno)
                if _typing_only(statement):
                    continue
                if isinstance(
                    statement, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Assert)
                ):
                    linked = _declaration_lines(source, {node.lineno})
                    if linked is not None:
                        if not isinstance(statement, ast.Assert):
                            consumers = _readers(ref, path, linked, visited)
                            if consumers is None:
                                return None
                            for target, read_blocks in consumers.items():
                                readers.setdefault(target, set()).update(read_blocks)
                        continue
                # An unchanged declarative class reads this binding while its module loads, so what can differ is the
                # class: every reader of its name in any module, plus the tests that run or read this module. Any other
                # statement can change another module's state, so it keeps every importer.
                bound = _bound_names(source, statement)
                if bound is None:
                    return None
                if settings().source_module(path) is None:
                    _fail(
                        "CI_COVERAGE_UNMAPPED_DECLARATION",
                        f"{ref}:{path}:{node.lineno}",
                    )
                consumers = _readers(ref, path, bound, visited)
                if consumers is None:
                    return None
                for target, read_blocks in consumers.items():
                    readers.setdefault(target, set()).update(read_blocks)
                readers.setdefault(path, set()).add(MODULE_STATE)
                continue
            if settings().source_module(path) is None:
                _fail("CI_COVERAGE_UNMAPPED_DECLARATION", f"{ref}:{path}:{block}")
            readers.setdefault(path, set()).add(block)
    return readers


# ---------------------------------------------------------------- nightly side


def _rel_source(path: str) -> str | None:
    """A measured file's repository path: run from the checkout, or from its installed copy in site-packages."""
    if not path.endswith(".py"):
        return None
    for directory, module in settings().sources.items():
        for root in (f"{REPO_ROOT}/{directory}/", f"/site-packages/{module.replace('.', '/')}/"):
            _, found, rest = path.partition(root)
            if found:
                return f"{directory}/{rest}"
    return None


@functools.lru_cache(maxsize=4096)
def _header_lines(source: str) -> set[int]:
    """Decorator and def lines of every function: they run once at import, outside any test."""
    lines: set[int] = set()
    for node in ast.walk(_tree(source)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = min([node.lineno, *(d.lineno for d in node.decorator_list)])
            lines.update(range(first, node.body[0].lineno))
    return lines


def _nodeid(value: object) -> bool:
    return isinstance(value, str) and _nodeid_text(value)


# One nightly names 21,000 tests four million times.
@functools.lru_cache(maxsize=None)
def _nodeid_text(value: str) -> bool:
    if any(char in value for char in "\r\n\0"):
        return False
    path, sep, node = value.partition("::")
    return bool(
        sep
        and node
        and settings().is_test(path)
        and path.endswith(".py")
        and all(part not in {"", ".", ".."} for part in path.split("/"))
    )


def _validate_durations(value: object) -> None:
    if not isinstance(value, dict) or any(
        not _nodeid(node)
        or not isinstance(parts, list)
        or len(parts) != 3
        or any(
            type(seconds) not in (int, float)
            or not math.isfinite(seconds)
            or seconds < 0
            for seconds in parts
        )
        for node, parts in value.items()
    ):
        _fail(
            "CI_COVERAGE_NODE_DURATIONS_INVALID",
            "expected nodeid -> [setup, call, teardown]",
        )


def build_partial(data_files: list[Path], root: Path = REPO_ROOT, nodes: Iterable[str] = ()) -> dict:
    """Merge coverage data files into {file: {qualname: [pytest nodeids or SHARED]}}."""
    from coverage import CoverageData

    hits: dict[str, dict[str, set]] = {}
    spans: dict[str, list] = {}
    headers: dict[str, set[int]] = {}
    ran: dict[str, set[str]] = {}
    for node in nodes:
        ran.setdefault(node.partition("::")[0] + WHOLE_FILE, set()).add(node)
    for data_file in data_files:
        data = CoverageData(basename=str(data_file))
        data.read()
        for context in data.measured_contexts():
            if context and not _nodeid(context):
                _fail("CI_COVERAGE_NODE_CONTEXT_REQUIRED", repr(context))
        for measured in data.measured_files():
            rel = _rel_source(measured)
            if rel is None or not (root / rel).is_file():
                continue
            if rel not in spans:
                text = (root / rel).read_text(encoding="utf-8")
                spans[rel] = function_spans(text)
                headers[rel] = _header_lines(text)
            per_file = hits.setdefault(rel, {})
            for line, contexts in data.contexts_by_lineno(measured).items():
                # A def line executes at import with no test context; counting it marked every imported
                # function SHARED (89% of the map), so every PR fell back to the full import graph.
                # Only body lines say which tests run a function.
                if line in headers[rel]:
                    continue
                name = _innermost(spans[rel], line)
                if name is None:
                    continue
                owners = per_file.setdefault(name, set())
                for context in contexts:
                    owners.update(ran.get(context, {SHARED}) if context.endswith(WHOLE_FILE) else {context or SHARED})
    return {
        rel: {name: sorted(owners, key=str) for name, owners in sorted(funcs.items())}
        for rel, funcs in sorted(hits.items())
    }


def merge_partials(
    partials: list[dict], source_commit: str, pipeline: int, node_durations: dict
) -> dict:
    files: dict[str, dict[str, set]] = {}
    for partial in partials:
        for rel, funcs in partial.items():
            for name, owners in funcs.items():
                files.setdefault(rel, {}).setdefault(name, set()).update(owners)
    tests = sorted(
        {o for f in files.values() for s in f.values() for o in s if o != SHARED}
    )
    index = {t: i for i, t in enumerate(tests)}
    return {
        "schema_version": SCHEMA_VERSION,
        "node_durations": node_durations,
        "source_commit": source_commit,
        "pipeline_number": pipeline,
        "tests": tests,
        "files": {
            rel: {
                name: sorted(SHARED if o == SHARED else index[o] for o in owners)
                for name, owners in funcs.items()
            }
            for rel, funcs in files.items()
        },
    }


# pytest plugin: active only when loaded with -p ci_coverage_map. The CLI
# below runs before pytest is installed, so pytest is imported only here.
_cov = None


def _test_context(item) -> str:
    return item.nodeid


def pytest_configure(config):
    global _cov
    import coverage
    import pytest

    worker = getattr(config, "workerinput", {}).get("workerid", "main")
    out = Path(os.environ.get("CI_COVERAGE_DIR", REPO_ROOT / ".ci-coverage"))
    out.mkdir(parents=True, exist_ok=True)
    # sys.monitoring cores record only the first context per line; per-test maps need ctrace.
    os.environ.setdefault("COVERAGE_CORE", "ctrace")
    cov = coverage.Coverage(
        data_file=str(out / f".coverage.{worker}.{os.getpid()}"),
        source=[str(REPO_ROOT / directory) for directory in settings().sources],
        source_pkgs=list(settings().sources.values()),
        config_file=False,
    )
    cov.start()
    _cov = cov

    class Contexts:
        # The xdist controller receives every worker report. Store each phase
        # once, separately from the line data, so fixture cost is observable.
        durations = {}
        seen = set()

        def pytest_runtest_logreport(self, report):
            identity = report.nodeid, report.when
            if hasattr(config, "workerinput") or identity in self.seen:
                return
            self.seen.add(identity)
            phases = self.durations.setdefault(report.nodeid, [0.0, 0.0, 0.0])
            phases[("setup", "call", "teardown").index(report.when)] = report.duration

        def pytest_sessionfinish(self, session):
            if not hasattr(config, "workerinput"):
                (out / f"node-timings.{os.getpid()}.json").write_text(
                    json.dumps(self.durations, allow_nan=False)
                )

        @pytest.hookimpl(hookwrapper=True)
        def pytest_runtest_setup(self, item):
            cov.switch_context(_test_context(item))
            yield

        @pytest.hookimpl(hookwrapper=True)
        def pytest_runtest_teardown(self, item):
            yield
            # Wider-scoped fixture teardown after this test is shared work.
            cov.switch_context("")

        @pytest.hookimpl(hookwrapper=True)
        def pytest_fixture_setup(self, fixturedef, request):
            if fixturedef.scope == "function":
                yield
                return
            # Session and package fixtures serve many files: shared. A module or class fixture serves the tests of one
            # file, and marking it shared sent that file's setup to every test (393 of Hub's 683 shared functions).
            one_file = fixturedef.scope in ("class", "module")
            cov.switch_context(request.node.nodeid.partition("::")[0] + WHOLE_FILE if one_file else "")
            yield
            item = getattr(request, "_pyfuncitem", None)
            if item is not None:
                cov.switch_context(_test_context(item))

    config.pluginmanager.register(Contexts(), "ci-coverage-contexts")


def pytest_unconfigure(config):
    if _cov is not None:
        _cov.stop()
        _cov.save()


# ---------------------------------------------------------------- PR side


def _token() -> str:
    # The map lives in the forge package registry, so a package-read token is used when present; the shared git
    # read token can lack package scope (the release train's push got HTTP 403 with it).
    token = os.environ.get("GITEA_PACKAGE_TOKEN") or os.environ.get(
        "GEN_GITEA_READ_TOKEN"
    )
    if not token:
        _fail(
            "CI_COVERAGE_TOKEN_REQUIRED", "GITEA_PACKAGE_TOKEN or GEN_GITEA_READ_TOKEN"
        )
    return token


def _get(url: str) -> bytes:
    request = urllib.request.Request(
        url,
        headers={"Authorization": f"token {_token()}", "User-Agent": "gen-ci"},
    )
    # Every PR shard downloads all map shards from the forge package registry, so one gateway 504 or a cut
    # connection failed the whole PR run with no test executed. The same request is repeated a bounded three
    # times on a server error or a broken transfer; a 4xx answer is the registry's real reply and fails at once.
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            if exc.code < 500 or attempt == 2:
                raise
        except (
            urllib.error.URLError,
            TimeoutError,
            http.client.IncompleteRead,
            ConnectionError,
        ):
            if attempt == 2:
                raise
        time.sleep(2 * (attempt + 1))
    raise AssertionError("unreachable")


def _created(stamp: str) -> float:
    return dt.datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def _map_order(versions: list[dict], started: float, commit_time: float) -> list[int]:
    """Nightlies in the order this run may use them.

    Principle: every run of one commit reads the same map. A rerun skips the shards that already passed on that commit;
    if a newer map moved the split in between, a test could sit in a skipped shard this time and in a failed one last
    time, and run nowhere. So the newest map from before the commit comes first. A commit older than every map takes
    the oldest one, which later nightlies do not change either.
    """
    created: dict[int, float] = {}
    for version in versions:
        if version["name"] == settings().package:
            stamp = _created(version["created_at"])
            number = int(version["version"])
            created[number] = min(stamp, created.get(number, stamp))
    settled = [number for number in created if created[number] <= started - MAP_SETTLE_SECONDS]
    before = [number for number in settled if created[number] <= commit_time - MAP_SETTLE_SECONDS]
    return sorted(before, reverse=True) + sorted(set(settled) - set(before))


def _commit_time(started: float) -> float:
    """When the tested commit was made. The nightly has no earlier run to agree with, so it uses the newest map."""
    if os.environ.get("CI_PIPELINE_EVENT", "cron") == "cron":
        return started
    stamp = _git("show", "-s", "--format=%ct", os.environ.get("CI_COMMIT_SHA") or "HEAD")
    if not stamp:
        _fail("CI_COVERAGE_COMMIT_TIME_REQUIRED", os.environ.get("CI_COMMIT_SHA", "HEAD"))
    return float(stamp)


def fetch(shards: int, target: Path = MAP_PATH) -> dict:
    """Merge the newest nightly whose every shard published, into `target`."""
    if shards < 1:
        _fail("CI_COVERAGE_MAP_INVALID", f"shards={shards}")
    # Outside CI there is one reader, and its run begins now.
    started = float(os.environ.get("CI_PIPELINE_CREATED") or time.time())
    try:
        versions = json.loads(
            _get(f"{FORGE}/v1/packages/GEN?type=generic&q={settings().package}&limit=50")
        )
        pipelines = _map_order(versions, started, _commit_time(started))
    except CoverageMapError:
        raise
    except (OSError, http.client.HTTPException) as exc:
        _fail("CI_COVERAGE_MAP_UNAVAILABLE", f"package list: {exc}")
    except (KeyError, TypeError, ValueError):
        _fail("CI_COVERAGE_MAP_INVALID", "package list")
    pool = ThreadPoolExecutor(4)
    for pipeline in pipelines:
        part = functools.partial("{}/{}/shard-{}.json.gz".format, settings().package_url, pipeline)
        partials, commit, durations, coming = [], None, {}, {}
        expected_shards: int | None = None
        stamped_mode: bool | None = None
        k = 1
        try:
            while True:
                record = json.loads(
                    gzip.decompress(coming[k].result() if k in coming else _get(part(k)))
                )
                # An uploaded file counts only for the shard named inside its receipt.
                if record["shard"] != k:
                    _fail(
                        "CI_COVERAGE_MAP_INCOMPLETE", f"pipeline {pipeline} shard {k}"
                    )
                commit = commit or record["source_commit"]
                if record["source_commit"] != commit:
                    _fail(
                        "CI_COVERAGE_MAP_INCOMPLETE",
                        f"pipeline {pipeline} mixes commits",
                    )
                if record.get("schema_version") != SCHEMA_VERSION:
                    _fail(
                        "CI_COVERAGE_NODE_MAP_REQUIRED",
                        f"pipeline {pipeline}; run the node-map nightly",
                    )
                # Shard 1 stamps explicit shard_count so shard
                # count transitions (e.g. 16 -> 8) never drop or 404 across nightlies.
                # Only pre-stamp schema_version==2 artifacts without shard_count use the
                # caller-supplied legacy shard count (`shards`).
                has_count = "shard_count" in record
                if has_count:
                    rec_count = record["shard_count"]
                    if (
                        not isinstance(rec_count, int)
                        or isinstance(rec_count, bool)
                        or rec_count < 1
                    ):
                        _fail(
                            "CI_COVERAGE_MAP_INVALID",
                            f"pipeline {pipeline} shard {k} invalid shard_count",
                        )
                if k == 1:
                    stamped_mode = has_count
                    expected_shards = record["shard_count"] if has_count else shards
                    coming = {n: pool.submit(_get, part(n)) for n in range(2, expected_shards + 1)}
                else:
                    if has_count != stamped_mode:
                        _fail(
                            "CI_COVERAGE_MAP_INCOMPLETE",
                            f"pipeline {pipeline} shard {k} mixed shard_count stamping",
                        )
                    if stamped_mode and record["shard_count"] != expected_shards:
                        _fail(
                            "CI_COVERAGE_MAP_INCOMPLETE",
                            f"pipeline {pipeline} shard {k} shard_count mismatch",
                        )
                _validate_durations(record.get("node_durations"))
                if durations.keys() & record["node_durations"].keys():
                    _fail(
                        "CI_COVERAGE_NODE_DUPLICATE", f"pipeline {pipeline} shard {k}"
                    )
                durations.update(record["node_durations"])
                _validate_blocks(record.get("files"), lambda owners: all(o == SHARED or _nodeid(o) for o in owners))
                partials.append(record["files"])
                if k >= expected_shards:
                    break
                k += 1
        except urllib.error.HTTPError as exc:
            for download in coming.values():
                download.cancel()
            if exc.code == 404:
                continue  # that nightly did not finish publishing; try the one before.
            _fail(
                "CI_COVERAGE_MAP_UNAVAILABLE", f"pipeline {pipeline} shard {k}: {exc}"
            )
        except CoverageMapError:
            raise
        except (
            gzip.BadGzipFile,
            EOFError,
            KeyError,
            TypeError,
            ValueError,
            zlib.error,
        ):
            _fail("CI_COVERAGE_MAP_INVALID", f"pipeline {pipeline} shard {k}")
        except (OSError, http.client.HTTPException) as exc:
            _fail(
                "CI_COVERAGE_MAP_UNAVAILABLE", f"pipeline {pipeline} shard {k}: {exc}"
            )
        merged = merge_partials(partials, commit, pipeline, durations)
        # A concurrent hook can read only a complete map, even if a writer stops.
        try:
            with tempfile.TemporaryDirectory(dir=target.parent) as directory:
                pending = Path(directory) / target.name
                pending.write_text(json.dumps(merged, separators=(",", ":")))
                pending.replace(target)
        except OSError as exc:
            _fail("CI_COVERAGE_MAP_WRITE_FAILED", f"{target.name}: {exc}")
        return merged
    _fail(
        "CI_COVERAGE_MAP_UNAVAILABLE", "no complete nightly coverage map is published"
    )


def publish(path: Path, pipeline: int, shard: int) -> None:
    token = os.environ.get("GITEA_PACKAGE_TOKEN") or _fail(
        "CI_COVERAGE_TOKEN_REQUIRED", "GITEA_PACKAGE_TOKEN"
    )
    request = urllib.request.Request(
        f"{settings().package_url}/{pipeline}/shard-{shard}.json.gz",
        data=path.read_bytes(),
        method="PUT",
        # urllib sends a form Content-Type on a body without one, and Gitea's generic
        # registry then parses the upload as multipart and fails with HTTP 500.
        headers={
            "Authorization": f"token {token}",
            "User-Agent": "gen-ci",
            "Content-Type": "application/octet-stream",
        },
    )
    urllib.request.urlopen(request, timeout=120).close()


def _validate_blocks(files: object, are_owners) -> None:
    if not isinstance(files, dict) or any(
        not isinstance(rel, str)
        or settings().source_module(rel) is None
        or not isinstance(blocks, dict)
        or any(
            not isinstance(block, str)
            or not isinstance(owners, list)
            or not are_owners(owners)
            for block, owners in blocks.items()
        )
        for rel, blocks in files.items()
    ):
        _fail("CI_COVERAGE_MAP_INVALID", "function owners")


def load(path: Path = MAP_PATH) -> dict:
    if not path.is_file():
        _fail("CI_COVERAGE_MAP_REQUIRED", str(path.name))
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        _fail("CI_COVERAGE_MAP_INVALID", str(path.name))
    if not isinstance(value, dict):
        _fail("CI_COVERAGE_MAP_INVALID", str(path.name))
    if value.get("schema_version") != SCHEMA_VERSION:
        _fail("CI_COVERAGE_NODE_MAP_REQUIRED", f"{path.name}; run the node-map nightly")
    if (
        not isinstance(value.get("source_commit"), str)
        or not re.fullmatch(r"[0-9a-f]{40}", value["source_commit"])
        or not isinstance(value.get("tests"), list)
        or not all(_nodeid(node) for node in value["tests"])
    ):
        _fail("CI_COVERAGE_MAP_INVALID", str(path.name))
    _validate_durations(value.get("node_durations"))
    _validate_blocks(
        value.get("files"),
        lambda owners: not owners
        or (set(map(type, owners)) == {int} and min(owners) >= SHARED and max(owners) < len(value["tests"])),
    )
    return value


def _git(*args: str) -> str | None:
    result = subprocess.run(
        ["git", *args], cwd=REPO_ROOT, text=True, capture_output=True, timeout=60
    )
    return result.stdout if result.returncode == 0 else None


_blobs: dict[str, tuple[str, frozenset[str]]] = {}


def _sources(ref: str) -> dict[str, tuple[str, frozenset[str]]]:
    # HEAD can move; a commit id cannot, so only its files are kept in memory.
    commit = ref if re.fullmatch(r"[0-9a-f]{40}", ref) else _git("rev-parse", "--verify", f"{ref}^{{commit}}")
    if commit is None:
        _fail("CI_COVERAGE_DIFF_UNAVAILABLE", ref)
    return _load_sources(REPO_ROOT, commit.strip(), (*settings().sources, *settings().tests))


@functools.lru_cache(maxsize=4)
def _load_sources(root: Path, commit: str, directories: tuple[str, ...]) -> dict[str, tuple[str, frozenset[str]]]:
    """Every Python source and test at one full commit id: path -> (text, its words).

    Two git calls load the whole commit. A git grep per changed name took over 30 s for many names with a short one.
    """
    listing = _git("ls-tree", "-r", "-z", commit, "--", *directories)
    if listing is None:
        _fail("CI_COVERAGE_DIFF_UNAVAILABLE", commit)
    # Regular files only: no symlinks or submodules.
    blobs = {
        path: meta.split()[2]
        for meta, path in (row.split("\t", 1) for row in listing.split("\0") if row)
        if path.endswith(".py") and meta.startswith("100")
    }
    missing = sorted(set(blobs.values()) - _blobs.keys())
    result = subprocess.run(
        ["git", "cat-file", "--batch"],
        cwd=root,
        input="".join(f"{blob}\n" for blob in missing).encode(),
        capture_output=True,
        timeout=60,
    )
    if result.returncode != 0:
        _fail("CI_COVERAGE_DIFF_UNAVAILABLE", f"{commit}: {result.stderr.decode(errors='replace').strip()}")
    out = result.stdout
    at = 0
    for blob in missing:
        end = out.index(b"\n", at)
        header = out[at:end].split()
        if header[1] != b"blob":
            _fail("CI_COVERAGE_DIFF_UNAVAILABLE", f"{commit}: {blob} not a blob")
        size = int(header[2])
        if len(out) < end + size + 2:
            _fail("CI_COVERAGE_DIFF_UNAVAILABLE", f"{commit}: {blob} cut short")
        text = out[end + 1 : end + 1 + size].decode(errors="replace")
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        _blobs[blob] = text, frozenset(re.findall(r"\w+", text))
        at = end + size + 2
    return {path: _blobs[blob] for path, blob in blobs.items()}


def _source(commit: str, path: str) -> str | None:
    return _sources(commit).get(path, (None,))[0]


@functools.lru_cache(maxsize=4096)
def _tree(source: str) -> ast.Module:
    """The parsed source; selection only reads it, so one tree serves every question about that text."""
    return ast.parse(source)


def changed_lines(base: str, head: str, rel: str) -> tuple[set[int], set[int]]:
    """(base lines removed or changed, head lines added or changed) for one file."""
    diff = _git("diff", "-U0", "--no-color", base, head, "--", rel)
    if diff is None:
        _fail("CI_COVERAGE_DIFF_UNAVAILABLE", f"{base}..{head}:{rel}")
    old: set[int] = set()
    new: set[int] = set()
    for line in diff.splitlines():
        match = _HUNK_RE.match(line)
        if match:
            o_start, o_count = int(match[1]), int(match[2] or 1)
            n_start, n_count = int(match[3]), int(match[4] or 1)
            old.update(range(o_start, o_start + o_count))
            new.update(range(n_start, n_start + n_count))
    return old, new


def only_binds_names(ref: str, rel: str) -> bool:
    """Whether loading this file defines names and does nothing else, so only its readers can notice it."""
    source = _git("show", f"{ref}:{rel}")
    if source is None:
        return False
    everything = set(range(1, len(source.splitlines()) + 1))
    return _declaration_lines(source, everything, set()) is not None


def _node_lines(node: ast.stmt) -> set[int]:
    first = min([node.lineno, *(d.lineno for d in getattr(node, "decorator_list", []))])
    return set(range(first, (node.end_lineno or first) + 1))


def _header(node: ast.stmt) -> str:
    """Everything of a function or class except its body."""
    return "|".join(
        ast.dump(value) if isinstance(value, ast.AST) else str([ast.dump(item) for item in value])
        for name, value in ast.iter_fields(node)
        if name != "body" and isinstance(value, (ast.AST, list))
    )


def changed_meaning(before: str, after: str, old: set[int], new: set[int]) -> tuple[set[int], set[int]]:
    """Keep only the changed lines whose statement does something else than before.

    Principle: selection follows what the code does, not how it is written. Reformatting one file used to run all
    974 minutes of tests, because a rewrapped signature looks like a changed one. Statements that parse to the same
    tree, in the same order, are the same code; a moved statement still counts as changed. Docstrings are part of the
    tree on purpose, because some of them are prompts.
    """
    unchanged: tuple[set[int], set[int]] = (set(), set())
    changed: tuple[set[int], set[int]] = (set(), set())

    def compare(left: list[ast.stmt], right: list[ast.stmt]) -> None:
        blocks = difflib.SequenceMatcher(
            None, [ast.dump(node) for node in left], [ast.dump(node) for node in right], autojunk=False
        ).get_opcodes()
        for tag, i, i_end, j, j_end in blocks:
            sides = (left[i:i_end], right[j:j_end])
            if tag == "equal":
                for nodes, lines in zip(sides, unchanged, strict=True):
                    lines.update(*map(_node_lines, nodes))
                continue
            scopes = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            named = {node.name: node for node in sides[1] if isinstance(node, scopes)}
            twins = [
                (node, named[node.name])
                for node in sides[0]
                if isinstance(node, scopes)
                and type(named.get(node.name)) is type(node)
                and _header(node) == _header(named[node.name])
            ]
            same_header = {id(node) for pair in twins for node in pair}
            for nodes, git_lines, same, other in zip(sides, (old, new), unchanged, changed, strict=True):
                for node in nodes:
                    lines = _node_lines(node)
                    if id(node) in same_header:
                        first = min(_node_lines(node.body[0]))  # a decorator of the first method is not the header
                        same.update(line for line in lines if line < first)
                        lines = {line for line in lines if line >= first}
                        if isinstance(node, ast.ClassDef):
                            continue  # its body is compared below
                    # Git and this comparison can each call a different one of two swapped statements the moved one, so
                    # a statement without a counterpart counts as changed also when Git shows none of its lines.
                    other.update(lines & git_lines or lines)
            for node, twin in twins:
                if isinstance(node, ast.ClassDef):
                    compare(node.body, twin.body)

    compare(_tree(before).body, _tree(after).body)
    # Changed lines win: an unchanged statement can share its line with a changed one.
    return (old - unchanged[0]) | changed[0], (new - unchanged[1]) | changed[1]


def select(cov_map: dict, rel: str, base: str, head: str) -> Selection | None:
    """Select measured blocks; None explicitly marks an import-time effect."""
    if settings().source_module(rel) is None:
        _fail("CI_COVERAGE_UNMAPPED_DECLARATION", f"{rel} is not a measured source")
    snapshots = [_source(ref, rel) for ref in (base, head)]
    old, new = changed_lines(base, head, rel)
    if snapshots[0] is not None and snapshots[1] is not None:
        old, new = changed_meaning(snapshots[0], snapshots[1], old, new)
    functions = [
        {name for _, _, name in function_spans(source)} if source is not None else set()
        for source in snapshots
    ]
    stable_imports = (
        _import_sources(_tree(snapshots[0])) & _import_sources(_tree(snapshots[1]))
        if snapshots[0] is not None and snapshots[1] is not None
        else set()
    )
    changed: dict[str, set[str]] = {rel: set()}
    static_paths: set[str] = set()
    declarations = False
    for ref, source, lines, names, other in (
        (base, snapshots[0], old, functions[0], functions[1]),
        (head, snapshots[1], new, functions[1], functions[0]),
    ):
        if source is None:
            continue
        spans = function_spans(source)
        touched = {
            name for line in lines if (name := _innermost(spans, line)) is not None
        }
        changed[rel].update(touched if ref == base else touched & other)
        bindings = _declaration_lines(source, lines, stable_imports)
        if bindings is None:
            return None
        bindings.update(name for name in touched - other if ".<locals>." not in name)
        # References to a new class already cover its fields and methods. Do
        # not match an unrelated class's identically named instance members.
        bindings = {
            name
            for name in bindings
            if "." not in name or name.split(".", 1)[0] not in bindings
        }
        if bindings:
            declarations = True
            consumers = _readers(ref, rel, bindings)
            if consumers is None:
                return None
            for path, blocks in consumers.items():
                changed.setdefault(path, set()).update(blocks)
            if (
                not consumers
                and ref == head
                and bindings & (functions[1] - functions[0])
            ):
                static_paths.add(rel)

    tests: set[str] = set()
    shared_only = False
    seen: set[tuple[str, str]] = set()
    pending = list(changed.items())
    while pending:
        path, blocks = pending.pop()
        if settings().is_test(path):
            if Path(path).name.startswith("test_"):
                tests.add(path)
            else:
                static_paths.add(path)
            continue
        for name in blocks:
            if (path, name) in seen:
                continue
            seen.add((path, name))
            if name == MODULE_STATE:
                static_paths.add(path)
                pending.append((path, set(cov_map["files"].get(path, {}))))
                continue
            entry = cov_map["files"].get(path, {}).get(name, [])
            measured = {cov_map["tests"][i] for i in entry if i != SHARED}
            tests.update(measured)
            # One direct test says nothing about the tests that only need this code to have run at import or in setup.
            shared_only |= SHARED in entry
            if entry:
                continue
            # A valid diff can name functions added since the nightly, and an
            # old replay can name functions retired since then. Follow the
            # name in the two diff trees before asking for module importers.
            map_source = _git("show", f"{cov_map['source_commit']}:{path}")
            known_block = map_source is not None and name in {
                n for _, _, n in function_spans(map_source)
            }
            readers_found = False
            for ref in (base, head):
                if _source(ref, path) is None:
                    continue
                readers = _readers(ref, path, {name})
                if readers is None:
                    static_paths.add(path)
                    readers_found = True
                elif readers:
                    pending.extend(readers.items())
                    readers_found = True
            if not readers_found and not known_block:
                static_paths.add(path)
    tests = _reconcile_nodes(tests, cov_map["source_commit"], head)
    # The map knows no test written since it was recorded: one that names this module or a changed function may run it.
    newer = _git("diff", "--name-only", "--no-renames", cov_map["source_commit"], head, "--", *settings().tests)
    if newer is None:
        _fail("CI_COVERAGE_DIFF_UNAVAILABLE", f"{cov_map['source_commit']}..{head}")
    module = settings().source_module(settings().host(rel)) or rel
    named = {module.rpartition(".")[2], Path(rel).stem, *(name.rpartition(".")[2] for name in changed[rel])}
    sources = _sources(head)
    tests.update(
        path for path in newer.splitlines()
        if Path(path).name.startswith("test_") and path in sources and not named.isdisjoint(sources[path][1])
    )
    return Selection(tests, declarations, shared_only, frozenset(static_paths))


_READS_TEXT = re.compile(r"\bgetsource(?:lines|file)?\b|\bread_text\b|\bread_bytes\b|\bopen\(|\bast\.parse\b")
_WALKS = re.compile(r"\brglob\(|\.glob\(|\biglob\(|\bos\.walk\(|\biterdir\(")


@functools.lru_cache(maxsize=4)
def _text_reading_tests(commit: str) -> tuple[frozenset[str], dict[str, tuple[str, frozenset[str]]]]:
    """Tests that read source as text: those that search a whole tree, and the text and imports of the others."""
    roots = {part for source in settings().sources for part in (source.split("/")[0], source.split("/")[-1])}
    tree = re.compile(rf"""["'/](?:{"|".join(map(re.escape, sorted(roots)))})["'/]""")
    walkers, others = set(), {}
    for path, (text, _) in _sources(commit).items():
        if not (settings().is_test(path) and Path(path).name.startswith("test_") and _READS_TEXT.search(text)):
            continue
        # A test that follows import statements reads files it names nowhere.
        if (_WALKS.search(text) and tree.search(text)) or ("ast.parse" in text and "ast.Import" in text):
            walkers.add(path)
            continue
        names = set(re.findall(r"""["']([A-Za-z_]\w*(?:\.\w+)+)""", text))
        for node in ast.walk(_tree(text)):
            if isinstance(node, ast.Import):
                names.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                names.add(node.module)
                names.update(f"{node.module}.{alias.name}" for alias in node.names)
        others[path] = text, frozenset(names)
    return frozenset(walkers), others


def text_readers(rel: str, head: str) -> set[str]:
    """Tests at `head` that can read `rel` as text (a scan, `inspect.getsource`), which no recording shows.

    Principle: this is worked out from the tests themselves. A list kept by hand misses the next such test, and a PR
    then goes green on a change that test refuses. Every repository adds these to whatever `select` answers.
    """
    walkers, others = _text_reading_tests(_git("rev-parse", "--verify", f"{head}^{{commit}}").strip())
    modules = {settings().source_module(rel), settings().source_module(settings().host(rel))} - {None}
    name = Path(rel).name
    return walkers | {
        path for path, (text, names) in others.items()
        if (name != "__init__.py" and name in text) or modules & names
    }


def _defined_test_targets(source: str) -> set[str]:
    targets: set[str] = set()
    for node in _tree(source).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            targets.add(node.name)
        elif isinstance(node, ast.ClassDef):
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    targets.add(f"{node.name}::{child.name}")
    return targets


def _reconcile_nodes(tests: set[str], source_commit: str, head: str) -> set[str]:
    """Reconcile stale nightly node IDs against test files changed since source_commit."""
    # R-CORE-CI-MAPPING-ALL-REPOS: when main deletes or re-parametrizes a test after the
    # last nightly coverage map, reconcile stale node IDs against the current test AST so
    # PR shards never fail pytest collection with 'ERROR: not found' (and widen modified
    # parametrized tests to their function node so all current variants run).
    changed_raw = _git("diff", "--name-only", "--no-renames", source_commit, head, "--", *settings().tests)
    if not changed_raw:
        return tests
    changed_files = set(changed_raw.splitlines())
    if not changed_files:
        return tests
    ast_cache: dict[str, set[str] | None] = {}
    reconciled: set[str] = set()
    for node in tests:
        if "::" not in node:
            # A test file that read a changed name before this change may be deleted by it: nothing is left to run.
            if node not in changed_files or _source(head, node) is not None:
                reconciled.add(node)
            continue
        rel_test, item = node.split("::", 1)
        if rel_test not in changed_files:
            reconciled.add(node)
            continue
        if rel_test not in ast_cache:
            src = _git("show", f"{head}:{rel_test}")
            ast_cache[rel_test] = (
                _defined_test_targets(src) if src is not None else None
            )
        targets = ast_cache[rel_test]
        if targets is None:
            continue
        base_item = item.split("[", 1)[0]
        if base_item not in targets:
            continue
        # Emit the test file path (never an unmeasured function nodeid) when a
        # parametrized test file changed since the nightly, so sharding uses the
        # recorded file duration and executes every current parameter variant.
        reconciled.add(rel_test if "[" in item else node)
    return reconciled


# ------------------------------------------------------------------- shards


def measured_seconds(cov_map: dict) -> dict[str, float]:
    """Seconds of every test and of every test file in the map: setup, call and teardown together."""
    seconds: dict[str, float] = {}
    for node, parts in cov_map["node_durations"].items():
        seconds[node] = sum(parts)
        path = node.split("::", 1)[0]
        seconds[path] = seconds.get(path, 0.0) + seconds[node]
    return seconds


def split(targets: list[str], cov_map: dict, shards: int, fit: float = 0, per_file: float = 0) -> list[list[str]]:
    """Give every test target to exactly one shard so that all shards take about the same time.

    Principle (mav: shards are balanced again every night, by code): the times come from the last nightly's map and
    from nowhere else. A committed timing file goes stale without anyone noticing, and a split by name or by count
    puts the heavy files wherever they happen to sort. Every shard computes this alone, so the result depends only on
    the targets and on the map, and `fetch` gives all shards of one run the same map.

    `fit` starts fewer shards for a small selection: only as many as it needs at that many seconds each; the others get
    nothing. `per_file` adds the measured cost of starting one more test file, for suites of many small files.
    A target the nightly has not seen yet counts as an average file and is named in the log.
    """
    targets = sorted(set(targets))
    seconds = measured_seconds(cov_map)
    files = [value for name, value in seconds.items() if "::" not in name]
    if not files:
        _fail("CI_COVERAGE_NODE_DURATIONS_REQUIRED", "the map holds no test times")
    unmeasured = [target for target in targets if target not in seconds]
    if unmeasured:
        print(f"[ci-split] {len(unmeasured)} of {len(targets)} targets have no time yet: {' '.join(unmeasured[:5])}",
              file=sys.stderr)
    average = sum(files) / len(files)
    cost = {target: seconds.get(target, average) + per_file for target in targets}
    used = min(shards, max(1, math.ceil(sum(cost.values()) / fit))) if fit else shards
    plan: list[list[str]] = [[] for _ in range(shards)]
    loads = [0.0] * used
    # Heaviest first onto the lightest shard; names and shard numbers break ties, so every shard computes the same plan.
    for target in sorted(targets, key=lambda name: (-cost[name], name)):
        lightest = min(range(used), key=lambda index: (loads[index], index))
        plan[lightest].append(target)
        loads[lightest] += cost[target]
    print(f"[ci-split] planned seconds per shard: {' '.join(str(round(load)) for load in loads)}", file=sys.stderr)
    return [sorted(shard) for shard in plan]


def _split_command(argv: list[str]) -> int:
    """split K N [--fit SECONDS] [--per-file SECONDS]: targets on stdin, this shard's targets on stdout."""
    parser = argparse.ArgumentParser(prog="ci_coverage_map.py split")
    parser.add_argument("shard", type=int)
    parser.add_argument("shards", type=int)
    parser.add_argument("--fit", type=float, default=0)
    parser.add_argument("--per-file", type=float, default=0)
    args = parser.parse_args(argv)
    if not 1 <= args.shard <= args.shards or args.fit < 0 or args.per_file < 0:
        _fail("CI_COVERAGE_SPLIT_INVALID", f"shard {args.shard} of {args.shards}")
    targets = sys.stdin.read().split("\n")
    mine = split([name for name in targets if name], load(), args.shards, args.fit, args.per_file)[args.shard - 1]
    if mine:
        print("\n".join(mine))
    return 0


def main(argv: list[str]) -> int:
    command = argv[0] if argv else ""
    if command == "build":
        # build <out.json.gz>: this shard's partial map from .ci-coverage/.coverage.*
        out = Path(argv[1])
        directory = Path(os.environ.get("CI_COVERAGE_DIR", REPO_ROOT / ".ci-coverage"))
        files = sorted(directory.glob(".coverage.*"))
        if not files:
            _fail("CI_COVERAGE_DATA_MISSING", ".ci-coverage")
        commit = os.environ["CI_COMMIT_SHA"]
        shard = int(os.environ["CI_TEST_SHARD_INDEX"])
        shard_count = int(os.environ["CI_TEST_SHARD_COUNT"])
        if shard_count < 1 or not (1 <= shard <= shard_count):
            _fail(
                "CI_COVERAGE_MAP_INVALID",
                f"invalid shard {shard}/{shard_count}",
            )
        reports = sorted(directory.glob("node-timings.*.json"))
        if not reports:
            _fail("CI_COVERAGE_NODE_DURATIONS_REQUIRED", str(directory))
        durations = {}
        for report in reports:
            observed = json.loads(report.read_text())
            _validate_durations(observed)
            for node, parts in observed.items():
                # An alone retry can exercise new paths. Keep one conservative
                # duration per phase rather than charging the test twice.
                previous = durations.get(node, parts)
                durations[node] = [
                    max(a, b) for a, b in zip(previous, parts, strict=True)
                ]
        record = {
            "schema_version": SCHEMA_VERSION,
            "node_durations": durations,
            "source_commit": commit,
            "shard": shard,
            "shard_count": shard_count,
            "files": build_partial(files, REPO_ROOT, durations),
        }
        out.write_bytes(gzip.compress(json.dumps(record).encode()))
        return 0
    if command == "publish":
        path = Path(argv[1])
        if not path.is_file():
            _fail("CI_COVERAGE_SHARD_REQUIRED", str(path.name))
        shard = json.loads(gzip.decompress(path.read_bytes()))["shard"]
        publish(path, int(os.environ["CI_PIPELINE_NUMBER"]), shard)
        return 0
    if command == "fetch":
        merged = fetch(int(argv[1]))
        print(
            f"[ci-coverage] pipeline={merged['pipeline_number']} commit={merged['source_commit']} files={len(merged['files'])} tests={len(merged['tests'])}",
            file=sys.stderr,
        )
        return 0
    if command == "split":
        return _split_command(argv[1:])
    print("usage: ci_coverage_map.py build OUT | publish OUT | fetch SHARDS | split K N", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
