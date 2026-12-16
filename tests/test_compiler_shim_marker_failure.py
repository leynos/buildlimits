"""A shim that cannot record its compile must not leave a hit behind (ADR 014 D4)."""

import subprocess
import sys
from pathlib import Path

import pytest
from test_compiler_shim import MARKER_VARIABLE, _fake_compiler, _shim

from buildlimits.request_marker import parse_marker

SCOPE = "buildlimits-4242-g7.scope"

# Limit the file size, and ignore ``SIGXFSZ`` so a write past the limit fails
# with ``EFBIG`` instead of killing the process, then become the shim. The
# limit models a marker file system that fills part-way through a record.
_LIMITED_LAUNCH = (
    "import os, resource, signal, sys\n"
    "signal.signal(signal.SIGXFSZ, signal.SIG_IGN)\n"
    "limit = int(sys.argv[1])\n"
    "resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))\n"
    "os.execv(sys.argv[2], sys.argv[2:])\n"
)


def _marker_verdict(marker: Path) -> str:
    """Classify the marker as the supervisor would; a missing file proves nothing."""
    if not marker.exists():
        return "unreported"
    return parse_marker(marker.read_text(encoding="utf-8"), SCOPE)


@pytest.fixture
def shim(tmp_path: Path) -> Path:
    """Install a shim over a fake compiler and return the shim."""
    compiler = _fake_compiler(tmp_path / "toolchains", "stable")
    return _shim().install_shim(tmp_path / "shims", str(compiler))


def _compile_with_file_limit(
    shim: Path, marker: Path, limit: int, tmp_path: Path
) -> int:
    """Run a compile call whose marker cannot grow past ``limit`` bytes."""
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            _LIMITED_LAUNCH,
            str(limit),
            str(shim),
            "--out-dir",
            "o",
        ],
        env={
            "PATH": "/usr/bin:/bin",
            "FAKE_COMPILER_RECORD": str(tmp_path / "record"),
            MARKER_VARIABLE: str(marker),
        },
        capture_output=True,
        check=False,
        timeout=30,
    )
    return completed.returncode


@pytest.mark.parametrize(
    ("prefix", "limit"),
    [
        pytest.param("probe\nprobe\n", 12, id="append-refused-outright"),
        pytest.param("probe\nprobe\n", 16, id="append-cut-part-way"),
    ],
)
def test_a_failed_compile_append_after_probes_is_not_a_hit(
    shim: Path, tmp_path: Path, prefix: str, limit: int
) -> None:
    """Probes alone prove a hit, so losing the compile line must void them."""
    marker = tmp_path / "marker"
    marker.write_text(prefix, encoding="utf-8")

    status = _compile_with_file_limit(shim, marker, limit, tmp_path)

    assert status == 0, "the compiler still ran: the shim fails open"
    assert _marker_verdict(marker) == "unreported", "a lost compile is not a hit"


def test_a_compile_that_is_recorded_after_probes_is_still_classified(
    shim: Path, tmp_path: Path
) -> None:
    """The invalidation is for failures only; a healthy marker is untouched."""
    marker = tmp_path / "marker"
    marker.write_text("probe\nprobe\n", encoding="utf-8")

    status = _compile_with_file_limit(shim, marker, 1 << 20, tmp_path)

    assert status == 0, "the compiler ran"
    assert _marker_verdict(marker) == "server_compile", "the compile line was kept"
