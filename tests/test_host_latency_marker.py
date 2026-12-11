"""The quiet-host latency checks are selected only by their own target."""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
LATENCY = "tests/test_outcome_latency.py"
# Another opt-in module that CI's real-sccache job does run, so the pin proves
# the sccache marker still selects something and the split removed only latency.
SCCACHE = "tests/test_sccache_real_binary.py"


def _marker_of(target: str) -> tuple[str, str]:
    """Return the marker and opt-in variable the Makefile target selects."""
    lines = (ROOT / "Makefile").read_text(encoding="utf-8").splitlines()
    index = next(i for i, line in enumerate(lines) if line.startswith(f"{target}:"))
    recipe = lines[index + 1]
    variable = re.search(r"\b(BUILD_LIMITS_\w+)=1", recipe)
    marker = re.search(r"-m (\w+)", recipe)
    assert variable and marker, f"{target} sets an opt-in variable and a marker"
    return marker.group(1), variable.group(1)


def _selected(target: str, path: str) -> list[str]:
    """Collect the tests the target's marker and variable select in ``path``."""
    marker, variable = _marker_of(target)
    environment = {**os.environ, variable: "1"}
    environment.pop("PYTEST_ADDOPTS", None)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--collect-only",
            "-q",
            "-p",
            "no:cacheprovider",
            "-n",
            "0",
            "-m",
            marker,
            path,
        ],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    return [line for line in result.stdout.splitlines() if "::" in line]


@pytest.mark.timeout(240)
def test_the_latency_target_selects_the_latency_tests() -> None:
    """``make test-host-latency`` collects the latency measurements."""
    assert _selected("test-host-latency", LATENCY), "latency tests are selected"


@pytest.mark.timeout(240)
def test_the_sccache_target_leaves_the_latency_tests_out() -> None:
    """``make test-sccache-host`` must never pull a wall-clock limit into CI."""
    assert not _selected("test-sccache-host", LATENCY), "latency tests are excluded"
    assert _selected("test-sccache-host", SCCACHE), "real-sccache tests stay selected"
