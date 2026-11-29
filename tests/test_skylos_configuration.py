"""Keep narrow Skylos allowances tied to real collaborator dispatch."""

import ast
import tomllib
import typing as typ
from pathlib import Path

import pytest

EXPECTED_ENTRYPOINTS = {
    "buildlimits.groups.Groups.advance": "buildlimits/groups.py",
    "buildlimits.groups.Groups.remove": "buildlimits/groups.py",
    "buildlimits.nonblocking_child.NonBlockingChild.poll": (
        "buildlimits/nonblocking_child.py"
    ),
    "buildlimits.nonblocking_child.NonBlockingChild._read_available": (
        "buildlimits/nonblocking_child.py"
    ),
    "buildlimits.cache_recovery.CacheRecovery.tick": ("buildlimits/cache_recovery.py"),
    "buildlimits.cache_recovery.CacheRecovery.request_stop": (
        "buildlimits/cache_recovery.py"
    ),
    "buildlimits.cache_recovery.CacheRecovery._starved": (
        "buildlimits/cache_recovery.py"
    ),
    "buildlimits.cache_recovery.CacheRecovery._step": ("buildlimits/cache_recovery.py"),
    "buildlimits.cache_recovery.CacheRecovery._write_barrier": (
        "buildlimits/cache_recovery.py"
    ),
    "buildlimits.cache_recovery.CacheRecovery._try_stop": (
        "buildlimits/cache_recovery.py"
    ),
    "buildlimits.cache_recovery.CacheRecovery._account": (
        "buildlimits/cache_recovery.py"
    ),
    "buildlimits.cache_recovery.CacheRecovery._try_start": (
        "buildlimits/cache_recovery.py"
    ),
    "buildlimits.cache_recovery.CacheRecovery.reclaim_after_accounting": (
        "buildlimits/cache_recovery.py"
    ),
    "buildlimits.outcome_replay.H2Report.as_dict": "buildlimits/outcome_replay.py",
    "buildlimits.outcome_replay.H3Report.as_dict": "buildlimits/outcome_replay.py",
    "buildlimits.metrics.NullSink.emit": "buildlimits/metrics.py",
}


def test_skylos_exceptions_are_exact_and_name_existing_methods() -> None:
    """Pin every collaborator-dispatch exception to one real method and file."""
    repository = Path(__file__).resolve().parents[1]
    scoped_entries = _scoped_entries(repository)
    actual = {
        (entry["type"], full_name, path)
        for entry in scoped_entries
        for full_name in entry["full_name"]
        for path in entry["path"]
    }
    expected = {("method", name, path) for name, path in EXPECTED_ENTRYPOINTS.items()}
    assert actual == expected, "Skylos exceptions stay exact and file-scoped"

    for entry in scoped_entries:
        _assert_entry_names_a_real_method(repository, entry)


def _scoped_entries(repository: Path) -> list[dict[str, typ.Any]]:
    """Return the Skylos entries that name this repository's modules.

    Returns
    -------
    list[dict[str, Any]]
        Configured entries whose paths intersect the pinned exception paths.
    """
    with (repository / "pyproject.toml").open("rb") as config_file:
        config = tomllib.load(config_file)
    entries = config["tool"]["skylos"]["dead_code"]["entrypoints"]
    expected_paths = set(EXPECTED_ENTRYPOINTS.values())
    return [
        entry for entry in entries if expected_paths.intersection(entry.get("path", ()))
    ]


def _assert_entry_names_a_real_method(
    repository: Path, entry: dict[str, typ.Any]
) -> None:
    """Assert one exception's shape and that every named method exists."""
    assert set(entry) == {"type", "full_name", "path", "reason"}, (
        "each exception contains only its exact selector and explanation"
    )
    assert entry["reason"].strip(), "every exception explains its live call path"
    for full_name in entry["full_name"]:
        assert "*" not in full_name, "wildcard symbols are not allowed"
        for path_name in entry["path"]:
            _assert_method_exists(repository / path_name, full_name)


def _assert_method_exists(path: Path, full_name: str) -> None:
    """Assert that one dotted name names a method or a bound function."""
    module = ast.parse(path.read_text(encoding="utf-8"))
    _, class_name, method_name = full_name.rsplit(".", maxsplit=2)
    class_node = next(
        (
            node
            for node in module.body
            if isinstance(node, ast.ClassDef) and node.name == class_name
        ),
        None,
    )
    assert class_node is not None, f"{class_name} exists in {path}"
    for node in class_node.body:
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == method_name
        ):
            return
        bound = _bound_function(node, method_name)
        if bound is not None:
            _assert_bound_function_exists(path, module, bound)
            return
    msg = f"{class_name}.{method_name} exists in {path}"
    raise AssertionError(msg)


def _bound_function(node: ast.stmt, name: str) -> ast.expr | None:
    """Return the function a class statement binds ``name`` to, if any.

    A phase can be bound rather than defined, as ``ServerWatch`` does with its
    drain policy, so the contract accepts ``name: ClassVar = module.function``
    as long as the function it names exists.
    """
    if not isinstance(node, ast.AnnAssign):
        return None
    if not isinstance(node.target, ast.Name) or node.target.id != name:
        return None
    if not isinstance(node.value, ast.Attribute):
        return None
    if not isinstance(node.value.value, ast.Name):
        return None
    return node.value


def _assert_bound_function_exists(
    path: Path, module: ast.Module, value: ast.expr
) -> None:
    """Assert a bound class member names a function in an imported sibling."""
    assert isinstance(value, ast.Attribute), "a bound member names an attribute"
    assert isinstance(value.value, ast.Name), "the attribute root is a module"
    imported = {
        alias.name
        for node in module.body
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
    }
    assert value.value.id in imported, f"{value.value.id} is imported by {path}"
    target = path.parent / f"{value.value.id}.py"
    target_module = ast.parse(target.read_text(encoding="utf-8"))
    assert any(
        isinstance(node, ast.FunctionDef) and node.name == value.attr
        for node in target_module.body
    ), f"{target.name} defines {value.attr}"


@pytest.mark.parametrize(
    ("method", "arguments"),
    [
        ("launched", (object(), "group")),
        ("emptied", (object(),)),
        ("on_tick", (1.0,)),
        ("close", (1.0,)),
    ],
)
def test_null_shell_callbacks_remain_inert(
    method: str, arguments: tuple[object, ...]
) -> None:
    """Confirm underscore-prefixed protocol arguments remain safely ignored."""
    from buildlimits.supervisor_outcome_setup import NullOutcomeShell

    assert getattr(NullOutcomeShell, method)(*arguments) is None, (
        f"the null shell leaves {method} inert"
    )
