"""Walk Python statements with the aliases visible at each use.

The static architecture checks in import_graph_test_helpers consume these
visits to distinguish typing guards, filesystem constructors and composition
modules from unrelated local names. No package code is executed.
"""

import ast
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc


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


def resolve(node: ast.AST, aliases: dict[str, str]) -> str:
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


type Visit = tuple[ast.AST, dict[str, str]]


def executable(tree: ast.Module) -> cabc.Iterator[Visit]:
    """Traverse each statement with current and stable import bindings.

    Yields
    ------
    Visit
        Executable nodes with their visible aliases.
    """
    yield from _suite(tree.body, {}, {})


def _suite(
    statements: list[ast.stmt],
    aliases: dict[str, str],
    stable: dict[str, str],
    *,
    class_body: bool = False,
) -> cabc.Iterator[Visit]:
    """Apply local imports and subsequent replacements in statement order.

    Yields
    ------
    Visit
        Each statement with its own snapshot of the current bindings.
    """
    bindings = [_bound_names([statement]) for statement in statements]
    last = _last_bindings(bindings)
    for index, statement in enumerate(statements):
        aliases = _unshadowed(bindings[index], aliases)
        aliases.update(_bindings(statement))
        if not class_body:
            # Nested functions can observe later rebinding of a captured name.
            stable = {k: v for k, v in aliases.items() if last.get(k, -1) <= index}
        yield from _runtime_nodes(statement, aliases, stable)


def _runtime_nodes(
    node: ast.AST, aliases: dict[str, str], stable: dict[str, str]
) -> cabc.Iterator[Visit]:
    """Preserve lexical bindings across class bodies and skip typing guards.

    Yields
    ------
    Visit
        Executable nodes paired with the aliases visible at each use.
    """
    yield node, aliases
    if (
        isinstance(node, ast.If)
        and resolve(node.test, aliases) == "typing.TYPE_CHECKING"
    ):
        yield from _suite(node.orelse, aliases, stable)
        return
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
        stable = _unshadowed(_bound_names(ast.iter_child_nodes(node)), stable)
        aliases = stable
    for child in _children(node):
        if isinstance(child, list):
            yield from _suite(
                child, aliases, stable, class_body=isinstance(node, ast.ClassDef)
            )
        else:
            yield from _runtime_nodes(child, aliases, stable)


def _children(node: ast.AST) -> cabc.Iterator[ast.AST | list[ast.stmt]]:
    """Keep distinct statement suites separate, including if and else arms.

    Yields
    ------
    ast.AST | list[ast.stmt]
        An expression, auxiliary node or complete statement suite.
    """
    for _, field in ast.iter_fields(node):
        match field:
            case [ast.stmt(), *_]:
                yield field
            case list():
                yield from (child for child in field if isinstance(child, ast.AST))
            case ast.AST():
                yield field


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
