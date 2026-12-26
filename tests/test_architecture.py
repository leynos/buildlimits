"""Runtime dependency direction and replay checks for the admission package."""

import dataclasses
import time
import tomllib
from pathlib import Path

import pytest
from import_graph_test_helpers import runtime_imports

from buildlimits.admission_state import Counts
from buildlimits.recovery_starvation import (
    RECOVERY_STALE_DRAIN_SECONDS,
    StarvationReading,
    starvation,
)

_PACKAGE = Path(__file__).parents[1] / "buildlimits"
_HOST = frozenset({
    "asyncio",
    "ctypes",
    "fcntl",
    "filesystem",
    "guildmaster",
    "logging",
    "opentelemetry",
    "os",
    "resource",
    "selectors",
    "shutil",
    "signal",
    "socket",
    "subprocess",
    "sys",
    "tempfile",
    "threading",
    "time",
})


def _graph(package: Path) -> dict[str, set[str]]:
    """Resolve each source file once, including nested package initializers."""
    sources: dict[str, tuple[Path, str]] = {}
    for path in package.rglob("*.py"):
        parts = path.relative_to(package.parent).with_suffix("").parts
        name = ".".join(parts).removesuffix(".__init__")
        sources[name] = path, ".".join(parts[:-1])
    modules = set(sources)
    return {
        name: runtime_imports(path, parent, modules)
        for name, (path, parent) in sources.items()
    }


def _leaks(graph: dict[str, set[str]], root: str, forbidden: set[str]) -> set[str]:
    """Follow re-exports through cycles, stopping at each forbidden boundary."""
    seen: set[str] = set()
    pending = [root]
    leaks: set[str] = set()
    while pending:
        module = pending.pop()
        if module in seen:
            continue
        seen.add(module)
        targets = graph[module]
        boundaries = {
            target
            for target in targets
            if target in forbidden or target.partition(".")[0] in _HOST
        }
        leaks.update(boundaries)
        pending.extend((targets - boundaries) & graph.keys())
    return leaks


def _selection_edges(
    graph: dict[str, set[str]], composition: set[str]
) -> set[tuple[str, str]]:
    """Find every crossing into composition, including the first hop of a re-export."""
    return {
        (source, target)
        for source in graph.keys() - composition
        for target in graph[source] & composition
    }


def test_runtime_dependencies_point_inward() -> None:
    """Every module has one role and each policy or contract stays host-free."""
    graph = _graph(_PACKAGE)
    with Path(__file__).with_name("architecture.toml").open("rb") as stream:
        layers: dict[str, list[str]] = tomllib.load(stream)
    assert set(layers) == {
        "policy",
        "contract",
        "application",
        "adapter",
        "composition",
    }, "inventory must use the five architectural roles"
    inventory = [name for modules in layers.values() for name in modules]
    assert sorted(inventory) == sorted(graph), "classify each runtime module once"
    inner = set(layers["policy"] + layers["contract"])
    forbidden = graph.keys() - inner
    failures = {
        name: leaks for name in inner if (leaks := _leaks(graph, name, forbidden))
    }
    assert not failures, f"outward dependencies by policy or contract: {failures}"

    # These four callers share the outcome shell's setup values and wiring.
    expected = {
        (f"buildlimits.{name}", "buildlimits.supervisor_outcome_setup")
        for name in (
            "group_recovery",
            "outcome_resources",
            "outcome_shell_status",
            "supervisor_outcomes",
        )
    }
    assert _selection_edges(graph, set(layers["composition"])) == expected, (
        "review every new selector dependency and remove stale setup edges"
    )
    concrete = {
        "buildlimits.kache",
        "buildlimits.sccache",
        "buildlimits.pool",
        "buildlimits.groups",
    }
    for module in graph.keys() - set(layers["composition"]):
        imports = graph[module].copy()
        if module == "buildlimits.server_watch":
            # #141 moves this startup error to the capability boundary.
            assert "buildlimits.sccache.StartupAccountingError" in imports, (
                "remove the obsolete #141 exception"
            )
            imports -= {
                "buildlimits.sccache",
                "buildlimits.sccache.StartupAccountingError",
            }
            assert not any(
                name.startswith("buildlimits.sccache.") for name in imports
            ), "only the startup error is permitted"
        assert not imports & concrete, f"{module} imports a concrete implementation"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("import buildlimits.device", {"buildlimits.device"}),
        ("from .. import device", {"buildlimits.device"}),
        ("from .helper import read", {"buildlimits.device"}),
        ("from . import read", {"buildlimits.device"}),
        ("from pathlib import PurePath", set()),
        ("from pathlib import Path\nPath('a').with_suffix('.py')", set()),
        ("from pathlib import Path\nPath('a').read_text()", {"filesystem.read_text"}),
        ("from typing import TYPE_CHECKING as TC\nif TC:\n    import os", set()),
        ("import typing as t\nif t.TYPE_CHECKING:\n    import os", set()),
        ("if TC:\n    import os", {"os"}),
        (
            "import typing as typ\nif typ.TYPE_CHECKING:\n    from .. import device",
            set(),
        ),
        (
            "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    pass\nelse:\n    import os",
            {"os"},
        ),
    ],
)
def test_nested_policy_imports(tmp_path: Path, source: str, expected: set[str]) -> None:
    """Resolve sibling and parent modules, including package-level re-exports."""
    package = tmp_path / "buildlimits"
    nested = package / "nested"
    nested.mkdir(parents=True)
    (package / "device.py").touch()
    (nested / "helper.py").write_text("from ..device import read", encoding="utf-8")
    (nested / "__init__.py").write_text("from .helper import read", encoding="utf-8")
    (nested / "policy.py").write_text(source, encoding="utf-8")
    graph = _graph(package)
    assert (
        _leaks(graph, "buildlimits.nested.policy", {"buildlimits.device"}) == expected
    ), f"unexpected dependency for {source}"


def test_recovery_replays_the_observed_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only supplied age and cooldown evidence may cross the recovery deadline."""
    reading = StarvationReading(
        cache_mode="sccache",
        policy="starved",
        cooling=20,
        now=20,
        counts=Counts(
            queued=1,
            held=1,
            running=0,
            draining=0,
            server_drain=1,
            capacity=1,
            cached_moving=0,
        ),
        fault_kind="live_work",
        zero_visible_roots=False,
        drain_age=RECOVERY_STALE_DRAIN_SECONDS,
    )
    trigger = starvation(reading)
    assert trigger is not None, "the observed cooldown has ended"
    with monkeypatch.context() as host:
        host.setenv("BUILD_LIMITS_SOCKET", "/unavailable")
        host.setattr(time, "monotonic", lambda: pytest.fail("live clock read"))
        assert starvation(dataclasses.replace(reading, now=19)) is None, (
            "the cooldown still holds"
        )
        assert starvation(dataclasses.replace(reading, drain_age=0)) is None, (
            "fresh drains cannot trigger"
        )
        assert starvation(reading) == trigger, (
            "replaying the observation changed the decision"
        )


def test_selector_import_crosses_composition_boundary(tmp_path: Path) -> None:
    """An application cannot select a backend through the assembly module."""
    package = tmp_path / "buildlimits"
    package.mkdir()
    (package / "cache_backends.py").write_text(
        "import buildlimits.kache", encoding="utf-8"
    )
    (package / "client.py").write_text(
        "from buildlimits.cache_backends import select\nselect()", encoding="utf-8"
    )
    graph = _graph(package)
    assert _selection_edges(graph, {"buildlimits.cache_backends"}) == {
        ("buildlimits.client", "buildlimits.cache_backends")
    }, "the application reaches a backend selector"


def test_nested_initializer_runs_before_helper(tmp_path: Path) -> None:
    """Importing a pure helper executes its enclosing package's adapter code."""
    package = tmp_path / "buildlimits"
    nested = package / "nested"
    nested.mkdir(parents=True)
    (package / "__init__.py").write_text("import time", encoding="utf-8")
    (nested / "__init__.py").write_text("import os", encoding="utf-8")
    (nested / "helper.py").touch()
    (package / "policy.py").write_text(
        "import buildlimits.nested.helper", encoding="utf-8"
    )
    assert _leaks(_graph(package), "buildlimits.policy", set()) == {"os"}, (
        "nested initializer must run without replaying top-level initialization"
    )
