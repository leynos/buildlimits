"""Walk Python statements with the aliases visible at each use.

The static architecture checks in import_graph_test_helpers consume these
visits to distinguish typing guards, filesystem constructors and composition
modules from unrelated local names. No package code is executed.
"""

import ast
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc


type Aliases = dict[str, frozenset[str]]


def _bindings(statement: ast.stmt) -> Aliases:
    """Resolve import aliases in order so the final binding wins.

    Returns
    -------
    Aliases
        Local names mapped to their absolute source.
    """
    match statement:
        case ast.Import(names=names):
            return {
                alias.asname or alias.name.partition(".")[0]: frozenset({
                    alias.name if alias.asname else alias.name.partition(".")[0]
                })
                for alias in names
            }
        case ast.ImportFrom(level=0, module=module, names=names):
            return {
                alias.asname or alias.name: frozenset({f"{module}.{alias.name}"})
                for alias in names
            }
    return {}


def resolve(node: ast.AST, aliases: Aliases) -> set[str]:
    """Resolve the root of a dotted reference at its use site.

    Returns
    -------
    set[str]
        Possible qualified names, including an empty marker for unknown roots.
    """
    root, dot, suffix = ast.unparse(node).partition(".")
    return {name + dot + suffix if name else "" for name in aliases.get(root, ())}


def _last_bindings(bindings: list[set[str]]) -> dict[str, int]:
    """Index the last possible rebinding for deferred function bodies.

    Returns
    -------
    dict[str, int]
        Final statement index by name.
    """
    return {name: index for index, names in enumerate(bindings) for name in names}


type Visit = tuple[ast.AST, Aliases]


def executable(tree: ast.Module) -> cabc.Iterator[Visit]:
    """Traverse each statement with current and stable import bindings.

    Yields
    ------
    Visit
        Executable nodes with their visible aliases.
    """
    yield from _suite(tree.body, {}, {})[0]


def _suite(
    statements: list[ast.stmt],
    aliases: Aliases,
    stable: Aliases,
    *,
    class_body: bool = False,
) -> tuple[list[Visit], Aliases]:
    """Apply local imports and subsequent replacements in statement order.

    Returns
    -------
    tuple[list[Visit], Aliases]
        Executable nodes and the bindings at the end of the suite.
    """
    visits: list[Visit] = []
    bindings = [_bound_names([statement]) for statement in statements]
    last = _last_bindings(bindings)
    for index, statement in enumerate(statements):
        if isinstance(statement, ast.If):
            branch, aliases = _conditional(
                statement, aliases, stable, class_body=class_body
            )
            visits.extend(branch)
            continue
        aliases = _unshadowed(bindings[index], aliases)
        aliases.update(_bindings(statement))
        if not class_body:
            # Nested functions can observe later rebinding of a captured name.
            stable = {k: v for k, v in aliases.items() if last.get(k, -1) <= index}
        visits.extend(_runtime_nodes(statement, aliases, stable))
    return visits, aliases


def _conditional(
    node: ast.If, aliases: Aliases, stable: Aliases, *, class_body: bool
) -> tuple[list[Visit], Aliases]:
    """Merge alternative bindings without multiplying execution paths.

    Returns
    -------
    tuple[list[Visit], Aliases]
        Executable branches and names visible after the conditional.
    """
    visits: list[Visit] = [(node, aliases), *_runtime_nodes(node.test, aliases, stable)]
    alternative, other = _suite(node.orelse, aliases, stable, class_body=class_body)
    if resolve(node.test, aliases) == {"typing.TYPE_CHECKING"}:
        return visits + alternative, other
    branch, body = _suite(node.body, aliases, stable, class_body=class_body)
    # A missing name on one arm cannot prove a typing guard on every path.
    unknown = frozenset({""})
    return visits + branch + alternative, {
        name: body.get(name, unknown) | other.get(name, unknown)
        for name in body.keys() | other.keys()
    }


def _runtime_nodes(
    node: ast.AST, aliases: Aliases, stable: Aliases
) -> cabc.Iterator[Visit]:
    """Preserve lexical bindings across class bodies and skip typing guards.

    Yields
    ------
    Visit
        Executable nodes paired with the aliases visible at each use.
    """
    yield node, aliases
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
        stable = _unshadowed(_bound_names(ast.iter_child_nodes(node)), stable)
        aliases = stable
    for child in _children(node):
        if isinstance(child, list):
            yield from _suite(
                child, aliases, stable, class_body=isinstance(node, ast.ClassDef)
            )[0]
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


def _unshadowed(bindings: set[str], aliases: Aliases) -> Aliases:
    """Filter imports by the bindings introduced in this scope.

    Returns
    -------
    Aliases
        Aliases whose names remain untouched.
    """
    return {k: v for k, v in aliases.items() if k not in bindings}
