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


Compound = (
    ast.If
    | ast.Try
    | ast.TryStar
    | ast.Match
    | ast.With
    | ast.AsyncWith
    | ast.For
    | ast.AsyncFor
    | ast.While
)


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
        if isinstance(statement, Compound):
            branch, aliases = _compound(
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
    return visits + branch + alternative, _merge(body, other)


def _merge(left: Aliases, right: Aliases) -> Aliases:
    """Keep possible imports and require agreement for typing guards.

    Returns
    -------
    Aliases
        Names on either path with an unknown marker for absent bindings.
    """
    unknown = frozenset({""})
    return {
        name: left.get(name, unknown) | right.get(name, unknown)
        for name in left.keys() | right.keys()
    }


def _interrupted(
    aliases: Aliases, statements: list[ast.stmt], visits: list[Visit]
) -> Aliases:
    """Collect bindings visible before an exception interrupts a suite.

    Returns
    -------
    Aliases
        Possible imports at statement boundaries in this lexical scope.
    """
    local = set(_scope_nodes(statements))
    for node, bindings in visits:
        if isinstance(node, ast.stmt) and node in local:
            aliases = _merge(aliases, bindings)
    return aliases


def _attempt(
    node: ast.Try | ast.TryStar, aliases: Aliases, stable: Aliases, *, class_body: bool
) -> tuple[list[Visit], Aliases]:
    """Route successful imports through else and all outcomes through finally.

    Returns
    -------
    tuple[list[Visit], Aliases]
        Visited nodes and the bindings after finalization.
    """
    visits, success = _suite(node.body, aliases, stable, class_body=class_body)
    interrupted = _interrupted(aliases, node.body, visits)
    alternative, outgoing = _suite(node.orelse, success, stable, class_body=class_body)
    visits.extend(alternative)
    exceptional = _interrupted(interrupted, node.orelse, alternative)
    for handler in node.handlers:
        incoming = interrupted.copy()
        if handler.type:
            visits.extend(_runtime_nodes(handler.type, incoming, stable))
        if handler.name:
            incoming.pop(handler.name, None)
        caught, result = _suite(handler.body, incoming, stable, class_body=class_body)
        visits.extend(caught)
        exceptional = _interrupted(exceptional, handler.body, caught)
        outgoing = _merge(outgoing, result)
    if not node.finalbody:
        return [(node, aliases), *visits], outgoing
    final, result = _suite(
        node.finalbody, _merge(outgoing, exceptional), stable, class_body=class_body
    )
    return [(node, aliases), *visits, *final], _continued(node, outgoing, result)


def _continued(
    node: ast.Try | ast.TryStar, outgoing: Aliases, result: Aliases
) -> Aliases:
    """Exclude exceptional paths that cannot fall through the final suite.

    Returns
    -------
    Aliases
        Normal bindings updated only where the final suite writes a name.
    """
    written = _bound_names(node.finalbody)
    continued = _unshadowed(written, outgoing)
    continued.update({k: v for k, v in result.items() if k in written})
    return continued


def _matching(
    node: ast.Match, aliases: Aliases, stable: Aliases, *, class_body: bool
) -> tuple[list[Visit], Aliases]:
    """Visit each case with its own captures and allow for no matching case.

    Returns
    -------
    tuple[list[Visit], Aliases]
        The subject, patterns, guards and suites with possible final aliases.
    """
    visits: list[Visit] = [
        (node, aliases),
        *_runtime_nodes(node.subject, aliases, stable),
    ]
    outgoing = aliases
    for part in node.cases:
        visits.extend(_runtime_nodes(part.pattern, aliases, stable))
        incoming = _unshadowed(_bound_names([part.pattern]), aliases)
        if part.guard:
            visits.extend(_runtime_nodes(part.guard, incoming, stable))
        branch, result = _suite(part.body, incoming, stable, class_body=class_body)
        visits.extend(branch)
        outgoing = _merge(outgoing, result)
    return visits, outgoing


def _compound(
    node: Compound, aliases: Aliases, stable: Aliases, *, class_body: bool
) -> tuple[list[Visit], Aliases]:
    """Retain imports across suites that share the enclosing lexical scope.

    Returns
    -------
    tuple[list[Visit], Aliases]
        Executable nodes and possible bindings, including skipped loop bodies.
    """
    match node:
        case ast.If():
            return _conditional(node, aliases, stable, class_body=class_body)
        case ast.Match():
            return _matching(node, aliases, stable, class_body=class_body)
        case ast.Try() | ast.TryStar():
            return _attempt(node, aliases, stable, class_body=class_body)
    visits: list[Visit] = [(node, aliases)]
    outgoing = aliases
    for part in _children(node):
        if isinstance(part, list):
            branch, result = _suite(part, outgoing, stable, class_body=class_body)
            visits.extend(branch)
            outgoing = _merge(outgoing, result)
        else:
            visits.extend(_runtime_nodes(part, outgoing, stable))
            outgoing = _unshadowed(_bound_names([part]), outgoing)
    return visits, outgoing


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
