"""Check runtime dependency direction across the whole buildlimits package.

Read tests/architecture.toml to classify policy, contract, application,
adapter and composition modules. Use tests/import_graph_test_helpers.py to
build the static import graph and check composition boundaries. Replay the
recovery deadline from recorded inputs without consulting the host.
"""

import dataclasses
import time
import tomllib
from pathlib import Path

import pytest
from import_graph_test_helpers import exception_uses, runtime_imports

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
    # The outcome shell re-exports the builder and label startup. Its own
    # outgoing dependencies still obey the application rules.
    selectors = composition | {"buildlimits.supervisor_outcomes"}
    return {
        (source, target)
        for source in graph.keys() - composition
        for target in graph[source] & selectors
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
    permitted = {
        "group_recovery": {"<module>", ".GroupEnding"},
        "outcome_resources": {"OUTCOME_CLOSE_SECONDS"},
        "outcome_shell_status": {"<module>", ".retention_document"},
        "supervisor_outcomes": {
            "<module>",
            "OUTCOME_CLOSE_SECONDS",
            "GroupEnding",
            "NullOutcomeShell",
            "build_shell",
            "start_labels",
            ".mint_generation",
            ".disabled_description",
            ".launch_payload",
            ".is_gate_due",
            ".quiet_inputs",
        },
    }
    expected = {
        (f"buildlimits.{name}", "buildlimits.supervisor_outcome_setup")
        for name in permitted
    }
    for caller, allowed in permitted.items():
        uses = exception_uses(_PACKAGE / f"{caller}.py", "supervisor_outcome_setup")
        assert uses == allowed, f"review outcome setup access in {caller}"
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
            assert exception_uses(_PACKAGE / "server_watch.py", "sccache") == {
                "StartupAccountingError"
            }, "only the named startup error import is permitted"
            imports.discard("buildlimits.sccache")
        assert not imports & concrete, f"{module} imports a concrete implementation"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("from buildlimits import device", {"buildlimits.device"}),
        ("import buildlimits.device", {"buildlimits.device"}),
        ("from .. import device", {"buildlimits.device"}),
        ("from .helper import read", {"buildlimits.device"}),
        ("from . import read", {"buildlimits.device"}),
        ("from pathlib import PurePath", set()),
        (
            (
                "from typing import TYPE_CHECKING as TC\n"
                "def outer():\n"
                "    if TC: from buildlimits import device\n"
                "    def inner(TC):\n"
                "        if TC: import os\n"
            ),
            {"os"},
        ),
        (
            "class Decoder:\n    def read_text(self): return 'a'\nDecoder().read_text()",
            set(),
        ),
        (
            "from typing import TYPE_CHECKING as TC\ndef run(TC):\n    if TC: import os",
            {"os"},
        ),
        ("import typing as t\ndef run(t):\n    if t.TYPE_CHECKING: import os", {"os"}),
        ("from pathlib import Path\nPath('a').with_suffix('.py')", set()),
        ("from pathlib import Path\nPath('a').read_text()", {"filesystem.read_text"}),
        ("from typing import TYPE_CHECKING as TC\nif TC:\n    import os", set()),
        ("import typing as t\nif t.TYPE_CHECKING:\n    import os", set()),
        (
            (
                "from typing import TYPE_CHECKING as TC\n"
                "def run():\n"
                "    if TC: import os\n"
                "TC = True\n"
                "run()"
            ),
            {"os"},
        ),
        (
            (
                "import typing as t\n"
                "class Controller:\n"
                "    if t.TYPE_CHECKING: import time\n"
                "    async def run(self):\n"
                "        if t.TYPE_CHECKING: import os\n"
                "import flags as t"
            ),
            {"os"},
        ),
        ("if TC:\n    import os", {"os"}),
        ("from typing import TYPE_CHECKING as TC\nTC = True\nif TC: import os", {"os"}),
        (
            "import typing as t\nimport flags as t\nif t.TYPE_CHECKING: import os",
            {"os"},
        ),
        (
            (
                "from typing import TYPE_CHECKING as TC\n"
                "if TC: import time\n"
                "TC = True\n"
                "if TC: import os"
            ),
            {"os"},
        ),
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


def test_startup_error_does_not_authorize_module_access(tmp_path: Path) -> None:
    """A second import must remain visible alongside the allowed symbol."""
    source = tmp_path / "server_watch.py"
    source.write_text(
        "from buildlimits.sccache import StartupAccountingError\n"
        "import buildlimits.sccache\n",
        encoding="utf-8",
    )
    assert exception_uses(source, "sccache") == {
        "StartupAccountingError",
        "import buildlimits.sccache",
    }, "the module import grants access beyond the named exception"


def test_existing_setup_edge_does_not_authorize_construction(tmp_path: Path) -> None:
    """The same module import can gain an unauthorized use without a new edge."""
    source = tmp_path / "group_recovery.py"
    source.write_text(
        "from buildlimits import supervisor_outcome_setup\n"
        "supervisor_outcome_setup.GroupEnding()\n"
        "supervisor_outcome_setup.build_shell()\n",
        encoding="utf-8",
    )
    assert exception_uses(source, "supervisor_outcome_setup") == {
        "<module>",
        ".GroupEnding",
        ".build_shell",
    }, "detect new selection through the existing import"


def test_assigning_the_setup_module_is_not_an_authorized_use(tmp_path: Path) -> None:
    """Copying the module must not bypass the qualified attribute check."""
    source = tmp_path / "group_recovery.py"
    source.write_text(
        "from buildlimits import supervisor_outcome_setup\n"
        "setup = supervisor_outcome_setup\n"
        "setup.build_shell()\n",
        encoding="utf-8",
    )
    assert "<bare module>" in exception_uses(source, "supervisor_outcome_setup"), (
        "a bare module reference can expose construction through an alias"
    )


def test_reexported_shell_builder_is_restricted_to_composition(tmp_path: Path) -> None:
    """The application cannot construct a shell through its public facade."""
    package = tmp_path / "buildlimits"
    package.mkdir()
    (package / "supervisor_outcomes.py").write_text(
        "from buildlimits.supervisor_outcome_setup import build_shell", encoding="utf-8"
    )
    (package / "client.py").write_text(
        "from buildlimits.supervisor_outcomes import build_shell as make\nmake()",
        encoding="utf-8",
    )
    (package / "supervisor.py").write_text(
        "from buildlimits import supervisor_outcomes\nsupervisor_outcomes.build_shell()",
        encoding="utf-8",
    )
    crossings = _selection_edges(_graph(package), {"buildlimits.supervisor"})
    assert ("buildlimits.client", "buildlimits.supervisor_outcomes") in crossings, (
        "a named re-export retains its composition restriction"
    )
    assert not any(source == "buildlimits.supervisor" for source, _ in crossings), (
        "the composition root can still build the shell"
    )
