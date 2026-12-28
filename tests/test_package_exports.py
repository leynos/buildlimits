"""Check the package's lazy public API before any export has been cached."""

import subprocess
import sys

import pytest

import buildlimits


@pytest.mark.parametrize("name", sorted(buildlimits.__all__))
def test_public_export_is_lazy_and_cached(name: str) -> None:
    """Resolve each public name against its defining module in a fresh process."""
    probe = """
import importlib
import sys
import buildlimits

name = sys.argv[1]
assert name not in vars(buildlimits)
value = getattr(buildlimits, name)
assert vars(buildlimits)[name] is value
module = importlib.import_module("buildlimits." + buildlimits._EXPORT_MODULES[name])
assert value is getattr(module, name)
"""
    subprocess.run([sys.executable, "-c", probe, name], check=True)


def test_export_inventory_in_fresh_process() -> None:
    """Keep the advertised names complete and reject unknown exports by name."""
    probe = """
import buildlimits

assert set(buildlimits.__all__) == set(buildlimits._EXPORT_MODULES)
try:
    getattr(buildlimits, "not_an_export")
except AttributeError as error:
    assert "module 'buildlimits' has no attribute 'not_an_export'" in str(error)
else:
    raise AssertionError("an unknown name must raise AttributeError")
"""
    subprocess.run([sys.executable, "-c", probe], check=True)
