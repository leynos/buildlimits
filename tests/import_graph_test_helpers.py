"""Resolve static runtime imports and exception-module usage for buildlimits.

The architecture tests in tests/test_architecture.py use runtime_imports
for re-export edges and exception_uses for permitted composition access.
Both track typing.TYPE_CHECKING guards, aliases and rebinding.
"""

import ast
import importlib.util
import typing as typ

from import_graph_scopes import executable, resolve

if typ.TYPE_CHECKING:
    from pathlib import Path

    from import_graph_scopes import Visit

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


def runtime_imports(path: Path, package: str, modules: set[str]) -> set[str]:
    """Resolve full imports and re-exports, e.g. from . import wire.

    Returns
    -------
    set[str]
        Dotted names for modules, symbols and representative filesystem calls.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node, aliases in executable(tree):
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
                and resolve(constructor, aliases) == "pathlib.Path"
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
        and resolve(node, aliases) == f"{PACKAGE}.{module}"
    )


def _module_access(visits: list[Visit], module: str) -> set[str]:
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
    visits = list(executable(tree))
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
