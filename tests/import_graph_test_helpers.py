"""Resolve static runtime imports and exception-module usage for buildlimits.

The architecture tests in tests/test_architecture.py use runtime_imports
for re-export edges and exception_uses for permitted composition access.
Both track typing.TYPE_CHECKING guards, aliases and rebinding.
"""

import ast
import importlib.util
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

PACKAGE = "buildlimits"


def _absolute_from(module: str, aliases: list[ast.alias]) -> set[str]:
    """Resolve one absolute ``from`` statement to package module names.

    Returns
    -------
    set[str]
        Package-relative names, empty for an external import.
    """
    if module == PACKAGE:
        return {alias.name.split(".")[0] for alias in aliases}
    if module.startswith(f"{PACKAGE}."):
        return {module.split(".")[1]}
    return set()


def _relative_from(module: str | None, aliases: list[ast.alias]) -> set[str]:
    """Resolve one same-package relative ``from`` statement.

    Returns
    -------
    set[str]
        The package-relative modules the statement names.
    """
    if module is not None:
        return {module.split(".")[0]}
    return {alias.name.split(".")[0] for alias in aliases}


def _node_modules(node: ast.AST) -> set[str]:
    """Resolve one import statement to package-relative module names.

    Returns
    -------
    set[str]
        Module names for ``import``, absolute ``from`` and same-package
        relative ``from`` statements; an empty set for anything else.
    """
    match node:
        case ast.Import(names=aliases):
            return {
                parts[1]
                for alias in aliases
                if (parts := alias.name.split("."))[0] == PACKAGE and len(parts) > 1
            }
        case ast.ImportFrom(module=module, names=aliases, level=0) if module:
            return _absolute_from(module, aliases)
        case ast.ImportFrom(module=module, names=aliases, level=1):
            return _relative_from(module, aliases)
        case _:
            return set()


def imported_modules(path: Path) -> set[str]:
    """Return the package modules one source file imports.

    ``if TYPE_CHECKING:`` blocks count, because they are static dependencies
    even when the interpreter never executes them.

    Returns
    -------
    set[str]
        Package-relative names from both import forms.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        names.update(_node_modules(node))
    return names


def package_closure(package: Path, roots: list[str] | tuple[str, ...]) -> set[str]:
    """Return every package module reachable from the given roots.

    Returns
    -------
    set[str]
        The transitive closure, including every root that has a module file.
    """
    seen: set[str] = set()
    pending = list(roots)
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        path = package / f"{name}.py"
        if not path.is_file():
            continue
        seen.add(name)
        pending.extend(imported_modules(path) - seen)
    return seen


def _bindings(statement: ast.stmt) -> dict[str, str]:
    """Resolve import aliases in order so the final binding wins.

    Returns
    -------
    dict[str, str]
        Local names mapped to their absolute source.
    """
    match statement:
        case ast.Import(names=names):
            return {
                alias.asname or alias.name.partition(".")[0]: (
                    alias.name if alias.asname else alias.name.partition(".")[0]
                )
                for alias in names
            }
        case ast.ImportFrom(level=0, module=module, names=names):
            return {
                alias.asname or alias.name: f"{module}.{alias.name}" for alias in names
            }
    return {}


def _resolve(node: ast.AST, aliases: dict[str, str]) -> str:
    """Resolve the root of a dotted reference at its use site.

    Returns
    -------
    str
        The imported name with its attribute suffix, or an empty string.
    """
    root, dot, suffix = ast.unparse(node).partition(".")
    return aliases[root] + dot + suffix if root in aliases else ""


def _last_bindings(bindings: list[set[str]]) -> dict[str, int]:
    """Index the last possible rebinding for deferred function bodies.

    Returns
    -------
    dict[str, int]
        Final statement index by name.
    """
    return {name: index for index, names in enumerate(bindings) for name in names}


type _Visit = tuple[ast.AST, dict[str, str]]


def _executable(tree: ast.Module) -> cabc.Iterator[_Visit]:
    """Traverse each statement with current and stable import bindings.

    Yields
    ------
    _Visit
        Executable nodes with their visible aliases.
    """
    bindings = [_bound_names([statement]) for statement in tree.body]
    last = _last_bindings(bindings)
    aliases: dict[str, str] = {}
    for index, statement in enumerate(tree.body):
        aliases = _unshadowed(bindings[index], aliases)
        aliases.update(_bindings(statement))
        stable = {k: v for k, v in aliases.items() if last[k] <= index}
        yield from _runtime_nodes(statement, aliases, stable)


def _runtime_nodes(
    node: ast.AST, aliases: dict[str, str], stable: dict[str, str]
) -> cabc.Iterator[_Visit]:
    """Preserve lexical bindings across class bodies and skip typing guards.

    Yields
    ------
    _Visit
        Executable nodes paired with the aliases visible at each use.
    """
    match node:
        case ast.ClassDef():
            aliases = _unshadowed(_bound_names(ast.iter_child_nodes(node)), aliases)
        case ast.FunctionDef() | ast.AsyncFunctionDef() | ast.Lambda():
            # Methods close over functions and globals, never the class.
            stable = _unshadowed(_bound_names(ast.iter_child_nodes(node)), stable)
            aliases = stable
    yield node, aliases
    children = (
        node.orelse
        if isinstance(node, ast.If)
        and _resolve(node.test, aliases) == "typing.TYPE_CHECKING"
        else ast.iter_child_nodes(node)
    )
    for child in children:
        yield from _runtime_nodes(child, aliases, stable)


def runtime_imports(path: Path, package: str, modules: set[str]) -> set[str]:
    """Resolve full imports and re-exports, e.g. from . import wire.

    Returns
    -------
    set[str]
        Dotted names for modules, symbols and representative filesystem calls.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node, aliases in _executable(tree):
        match node:
            case ast.Call(
                func=ast.Attribute(value=ast.Call(func=constructor), attr=method)
            ) if (
                method
                in {
                    "read_text",
                    "read_bytes",
                    "write_text",
                    "write_bytes",
                    "iterdir",
                }
                and _resolve(constructor, aliases) == "pathlib.Path"
            ):
                names.add(f"filesystem.{method}")
            case ast.Import():
                names.update(alias.name for alias in node.names)
            case ast.ImportFrom():
                target = importlib.util.resolve_name(
                    "." * node.level + (node.module or ""), package
                )
                candidates = {f"{target}.{alias.name}" for alias in node.names}
                # A package attribute can be a re-export from its initializer.
                if not candidates <= modules:
                    names.add(target)
                names.update(candidates)
    return names | (_parents(names) & modules)


def _parents(names: set[str]) -> set[str]:
    """Collect nested imports' enclosing modules, excluding the package root.

    Returns
    -------
    set[str]
        Possible initializers, for example buildlimits.predict for its report.
    """
    parents: set[str] = set()
    for name in names:
        parts = name.split(".")
        parents.update(".".join(parts[:end]) for end in range(2, len(parts)))
    return parents


def _scope_nodes(scope: cabc.Iterable[ast.AST]) -> cabc.Iterator[ast.AST]:
    """Visit bindings in one scope without entering nested scopes.

    Yields
    ------
    ast.AST
        A nested definition binds its name here, but owns its own parameters.
    """
    pending = list(scope)
    while pending:
        child = pending.pop()
        yield child
        if not isinstance(
            child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | ast.Lambda
        ):
            pending.extend(ast.iter_child_nodes(child))


def _bound_names(scope: cabc.Iterable[ast.AST]) -> set[str]:
    """Collect names introduced in a statement or local scope.

    Returns
    -------
    set[str]
        Parameters, assignments, definitions and import bindings.
    """
    bindings = set()
    for child in _scope_nodes(scope):
        match child:
            case (
                ast.FunctionDef(name=name)
                | ast.AsyncFunctionDef(name=name)
                | ast.ClassDef(name=name)
                | ast.MatchAs(name=str() as name)
                | ast.MatchStar(name=str() as name)
                | ast.MatchMapping(rest=str() as name)
                | ast.ExceptHandler(name=str() as name)
                | ast.arg(arg=name)
                | ast.Name(id=name, ctx=ast.Store())
            ):
                bindings.add(name)
            case ast.alias(name=name, asname=alias):
                bindings.add(alias or name.partition(".")[0])
    return bindings


def _unshadowed(bindings: set[str], aliases: dict[str, str]) -> dict[str, str]:
    """Filter imports by the bindings introduced in this scope.

    Returns
    -------
    dict[str, str]
        Aliases whose names remain untouched.
    """
    return {k: v for k, v in aliases.items() if k not in bindings}


def _from_access(node: ast.ImportFrom, module: str) -> set[str]:
    """Report each import on the exempt edge, rejecting untracked aliases.

    Returns
    -------
    set[str]
        Named imports and whole-module access markers.
    """
    source = importlib.util.resolve_name(
        "." * node.level + (node.module or ""), PACKAGE
    )
    if source == f"{PACKAGE}.{module}":
        return {ast.unparse(alias) for alias in node.names}
    if source == PACKAGE:
        return {
            ast.unparse(alias) if alias.asname else "<module>"
            for alias in node.names
            if alias.name == module
        }
    return set()


def _module_reference(node: ast.AST, aliases: dict[str, str], module: str) -> bool:
    """Identify both bare and package-qualified references.

    Returns
    -------
    bool
        Whether the expression denotes the exempt module.
    """
    if isinstance(node, ast.Name):
        return node.id == module
    return (
        isinstance(node, ast.Attribute)
        and _resolve(node, aliases) == f"{PACKAGE}.{module}"
    )


def _module_access(visits: list[_Visit], module: str) -> set[str]:
    """Distinguish direct attributes from module references that can escape.

    Returns
    -------
    set[str]
        Qualified members and a marker for any indirect use.
    """
    references = {
        node for node, aliases in visits if _module_reference(node, aliases, module)
    }
    attributes = {
        node.value: f".{node.attr}"
        for node, _ in visits
        if isinstance(node, ast.Attribute) and node.value in references
    }
    uses = set(attributes.values())
    if references - attributes.keys():
        uses.add("<bare module>")
    return uses


def exception_uses(path: Path, module: str) -> set[str]:
    """Separate whole-module imports, named imports and uses on exempt edges.

    Returns
    -------
    set[str]
        Imported names, module access markers and referenced attributes.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    visits = list(_executable(tree))
    target = f"{PACKAGE}.{module}"
    uses = _module_access(visits, module)
    for node, _ in visits:
        match node:
            case ast.Import(names=aliases):
                if any(alias.name == target for alias in aliases):
                    uses.add(f"import {target}")
            case ast.ImportFrom():
                uses.update(_from_access(node, module))
            case ast.Name(id="build_shell" | "start_labels", ctx=ast.Load()):
                uses.add("<used re-export>")
    return uses
