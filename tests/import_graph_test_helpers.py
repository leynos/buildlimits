"""Resolve the package's own import graph for static boundary tests."""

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
        The package-relative modules the statement names, or an empty set
        when the statement imports from outside the package.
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

    Parameters
    ----------
    path : Path
        A module file inside the package.

    Returns
    -------
    set[str]
        Module names relative to the package, over both ``import`` and
        ``from`` statements.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        names.update(_node_modules(node))
    return names


def package_closure(package: Path, roots: list[str] | tuple[str, ...]) -> set[str]:
    """Return every package module reachable from the given roots.

    Parameters
    ----------
    package : Path
        The package directory holding the flat module files.
    roots : list[str] | tuple[str, ...]
        Package-relative module names to start from.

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


def _bindings(
    statements: cabc.Iterable[ast.stmt], module: str, member: str
) -> set[str]:
    """Resolve a standard-library member through module-level import aliases.

    Returns
    -------
    set[str]
        Names for the member, for example TC and t.TYPE_CHECKING.
    """
    names: set[str] = set()
    for statement in statements:
        match statement:
            case ast.Import(names=aliases):
                names.update(
                    f"{alias.asname or module}.{member}"
                    for alias in aliases
                    if alias.name == module
                )
            case ast.ImportFrom(module=source, level=0, names=aliases) if (
                source == module
            ):
                names.update(
                    alias.asname or member for alias in aliases if alias.name == member
                )
    return names


def _last_bindings(bindings: list[set[str]]) -> dict[str, int]:
    """Index the last possible rebinding without rescanning later statements.

    Returns
    -------
    dict[str, int]
        The final module statement index for each bound name.
    """
    return {name: index for index, names in enumerate(bindings) for name in names}


def _executable(tree: ast.Module) -> cabc.Iterator[ast.AST]:
    """Traverse the tree using its own imported guard bindings.

    Yields
    ------
    ast.AST
        Nodes on potentially executable paths.
    """
    bindings = [_bound_names([statement]) for statement in tree.body]
    last = _last_bindings(bindings)
    guards: set[str] = set()
    for index, statement in enumerate(tree.body):
        # Immediate branches use current bindings. A deferred function can
        # observe any later rebinding, even if the guard is restored afterwards.
        guards = _unshadowed(bindings[index], guards)
        guards.update(_bindings([statement], "typing", "TYPE_CHECKING"))
        stable = {guard for guard in guards if last[guard.partition(".")[0]] <= index}
        yield from _runtime_nodes(statement, guards, stable)


def _runtime_nodes(
    node: ast.AST, guards: set[str], stable: set[str]
) -> cabc.Iterator[ast.AST]:
    """Visit executable branches, including the else of a typing guard.

    Yields
    ------
    ast.AST
        Each node except those under a type-only guard.
    """
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
        guards = _unshadowed(_bound_names(ast.iter_child_nodes(node)), guards)
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
        guards = guards.intersection(stable)
    yield node
    children = (
        node.orelse
        if isinstance(node, ast.If) and ast.unparse(node.test) in guards
        else ast.iter_child_nodes(node)
    )
    for child in children:
        yield from _runtime_nodes(child, guards, stable)


def runtime_imports(path: Path, package: str, modules: set[str]) -> set[str]:
    """Resolve imports to full names, including possible re-export edges.

    For example, `from . import wire` in buildlimits names buildlimits.wire.
    Consumers intersect the result with known modules to discard attributes.

    Returns
    -------
    set[str]
        Dotted names for modules, symbols and representative filesystem calls.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    constructors = _bindings(tree.body, "pathlib", "Path")
    for node in _executable(tree):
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
                and ast.unparse(constructor) in constructors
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
                | ast.arg(arg=name)
                | ast.Name(id=name, ctx=ast.Store())
            ):
                bindings.add(name)
            case ast.alias(name=name, asname=alias):
                bindings.add(alias or name.partition(".")[0])
    return bindings


def _unshadowed(bindings: set[str], guards: set[str]) -> set[str]:
    """Retain guards whose root is untouched by these bindings.

    Returns
    -------
    set[str]
        Guards still justified by the original typing import.
    """
    return {guard for guard in guards if guard.partition(".")[0] not in bindings}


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


def _module_access(nodes: list[ast.AST], module: str) -> set[str]:
    """Distinguish direct attributes from module references that can escape.

    Returns
    -------
    set[str]
        Qualified members and a marker for any indirect use.
    """
    references = {
        node for node in nodes if isinstance(node, ast.Name) and node.id == module
    }
    attributes = {
        node.value: f".{node.attr}"
        for node in nodes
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
    nodes = list(_executable(tree))
    target = f"{PACKAGE}.{module}"
    uses = _module_access(nodes, module)
    for node in nodes:
        match node:
            case ast.Import(names=aliases):
                if any(alias.name == target for alias in aliases):
                    uses.add(f"import {target}")
            case ast.ImportFrom():
                uses.update(_from_access(node, module))
            case ast.Name(id="build_shell" | "start_labels", ctx=ast.Load()):
                uses.add("<used re-export>")
    return uses
