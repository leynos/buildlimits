"""Fresh-process tests for portable policy and platform resource discovery."""

import subprocess
import sys

import pytest


@pytest.mark.parametrize(
    "probe",
    [
        pytest.param(
            """
import builtins
original = builtins.__import__
def portable(name, *args, **kwargs):
    if name in {'resource', 'fcntl'}:
        raise ImportError('platform dependency: ' + name)
    return original(name, *args, **kwargs)
builtins.__import__ = portable
from buildlimits.attribute_policy import ProcessAttributes, plan_attributes
assert plan_attributes(ProcessAttributes(18, 0, {}), 0, {}).umask == 18
""",
            id="policy-does-not-import-platform-modules",
        ),
        pytest.param(
            """
import resource
del resource.RLIMIT_AS
from buildlimits.attributes import RLIMIT_NAMES, current_limits
assert 'RLIMIT_AS' not in RLIMIT_NAMES
assert 'RLIMIT_AS' not in current_limits()
assert 'RLIMIT_NOFILE' in current_limits()
""",
            id="sampling-excludes-unsupported-resource",
        ),
    ],
)
def test_platform_boundary_in_fresh_process(probe: str) -> None:
    """Check policy portability and resource discovery before module caching."""
    result = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
