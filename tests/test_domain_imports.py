"""Enforce the direct dependency boundaries of admission and recovery."""

from pathlib import Path

import pytest
from import_graph_test_helpers import imported_modules

import buildlimits.admission as admission_module

_WIRE = frozenset({"protocol", "replies", "framing", "wire"})


_RECOVERY = _WIRE | {
    "cache_recovery",
    "systemd",
    "journal",
    "recovery_guidance",
    "recovery_reporting",
}


@pytest.mark.parametrize(
    ("name", "forbidden"),
    [
        ("admission.py", _WIRE | {"requesters"}),
        ("effects.py", _WIRE | {"requesters"}),
        ("attributes.py", _WIRE | {"requesters"}),
        # The shell's placement code tracks requests but speaks no protocol.
        ("groups.py", _WIRE),
        ("recovery_policy.py", _RECOVERY),
        ("recovery_effects.py", _RECOVERY),
        ("recovery_view.py", _WIRE | {"systemd", "journal", "recovery_reporting"}),
        ("recovery_outlook.py", _RECOVERY),
        ("recovery_roots.py", _RECOVERY),
        ("recovery_guidance.py", _WIRE | {"journal", "metrics", "recovery_reporting"}),
        (
            "recovery_starvation.py",
            _WIRE | {"requesters", "recovery_barrier", "sccache", "systemd", "journal"},
        ),
    ],
)
def test_domain_modules_import_no_transport(
    name: str, forbidden: frozenset[str]
) -> None:
    """Domain policy depends on no wire, framing, reply or request module."""
    source_dir = Path(admission_module.__file__).parent
    _check_boundary(source_dir / name, forbidden)


def _check_boundary(path: Path, forbidden: frozenset[str]) -> None:
    """Reject forbidden dependencies anywhere in a domain module."""
    imported = imported_modules(path)
    assert not imported & forbidden, f"{path.name} imports {imported & forbidden}"


@pytest.mark.parametrize(
    "statement",
    [
        "from buildlimits import systemd",
        "import buildlimits.systemd",
        "from buildlimits import recovery_roots, systemd as manager",
        "import buildlimits.systemd as manager",
        "from . import systemd",
    ],
)
def test_recovery_rejects_manager_imports(tmp_path: Path, statement: str) -> None:
    """Package, dotted and relative spellings must all expose the dependency."""
    module = tmp_path / "recovery_policy.py"
    module.write_text(statement, encoding="utf-8")
    with pytest.raises(AssertionError, match="systemd"):
        _check_boundary(module, _RECOVERY)
