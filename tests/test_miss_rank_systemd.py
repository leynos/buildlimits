"""Rank actual sccache compiles through a disposable supervisor and user units."""

import contextlib
import os
import shutil
import sys
from pathlib import Path

import pytest
from cached_unit_files import CachedUnits
from harness_units import manager_env, unit_properties
from sccache_host import _read_stats, sccache_host_marks
from systemd_harness import Harness, HarnessOptions, systemd_user_marks, wait_for

from buildlimits.compiler_resolution import Resolved, resolve_compiler_may_start_proxy

pytestmark = [
    *sccache_host_marks(),
    *systemd_user_marks("needs isolated supervisor and real sccache units"),
    pytest.mark.timeout(180),
]


class RealCacheHarness(Harness):
    """Use the production cache executable with the harness's owned units."""

    def _start_cached(self, argv: list[str]) -> None:
        """Start a foreground real server after the supervisor is ready."""
        executable = shutil.which("sccache")
        assert executable, "host check requires sccache"
        configuration = self.runtime / "supervisor.toml"
        text = configuration.read_text()
        text = text.replace(str(self.runtime / "fake-sccache"), executable)
        configuration.write_text(text)
        server = (
            "import os; "
            f"os.environ.update(SCCACHE_DIR={str(self.work / 'cache')!r}, "
            "SCCACHE_NO_DAEMON='1', SCCACHE_START_SERVER='1'); "
            f"os.execv({executable!r}, [{executable!r}])"
        )
        self.cached_units = CachedUnits(self, manager_env())
        self.cached_units.install(argv, [sys.executable, "-c", server])
        self.cached_units.start()
        assert wait_for((self.runtime / "sccache.sock").exists), self.journal()


def _score(unit: str) -> int:
    """Read the OOM score of the live process owned by a fixture unit."""
    pid = unit_properties(unit, "MainPID")["MainPID"]
    return int(Path(f"/proc/{pid}/oom_score_adj").read_text(encoding="ascii"))


def _compiler(root: Path) -> tuple[Path, Path]:
    """Wrap the concrete compiler with a score observation before its exec."""
    found = resolve_compiler_may_start_proxy(("rustc",), dict(os.environ), str(root))
    assert isinstance(found, Resolved), found
    executable = root / "toolchain" / "rustc"
    executable.parent.mkdir()
    record = root / "scores"
    executable.write_text(
        '#!/bin/sh\ncase " $* " in *" --print "*) ;; *" --out-dir "*)\n'
        f'cat /proc/self/oom_score_adj >> "{record}" ;; esac\n'
        f'exec "{found.path}" "$@"\n'
    )
    executable.chmod(0o755)
    return executable, record


@pytest.mark.parametrize(
    ("crate_type", "block_shim"),
    [("lib", False), ("bin", False), ("lib", True)],
    ids=["miss", "not-cached", "shim-unavailable"],
)
def test_only_the_compile_is_ranked_through_real_supervisor_and_cache(
    crate_type: str,
    *,
    block_shim: bool,
) -> None:
    """Cacheable misses and unsupported bin requests leave both owners unchanged."""
    options = HarnessOptions(compiler_oom_score_adj=800)
    with contextlib.closing(
        RealCacheHarness(1, cached=True, options=options)
    ) as harness:
        harness.start()
        before = (_score(harness.unit), _score(harness.sccache_unit))
        assert max(before) < 800, "host must permit raising the compile score"
        if block_shim:
            (harness.runtime / "shims").touch()
        compiler, record = _compiler(harness.work)
        source = harness.work / "demo.rs"
        source.write_text("pub fn main() {}\n")
        output = harness.work / "output"
        output.mkdir()
        argv = (
            str(compiler),
            "--crate-name",
            "demo",
            "--crate-type",
            crate_type,
            "--emit=metadata",
            "--out-dir",
            str(output),
            str(source),
        )
        with harness.invoke(argv, piped=True) as process:
            stdout, stderr = process.communicate(timeout=120)
            assert process.returncode == 0, (stdout, stderr, harness.journal())
        document = _read_stats(
            shutil.which("sccache") or "sccache",
            {**os.environ, "SCCACHE_SERVER_UDS": str(harness.runtime / "sccache.sock")},
        )
        stats = document["stats"]
        assert isinstance(stats, dict), stats
        if crate_type == "bin":
            assert stats["requests_not_cacheable"] == 1, stats
        else:
            assert sum(stats["cache_misses"]["counts"].values()) == 1, stats
        expected = before[1] if block_shim else 800
        assert record.read_text().split() == [str(expected)], "observed compiler score"
        if block_shim:
            assert harness.journal().count("shim_install_failed") == 1, (
                "the server-side fallback carries its own warning"
            )
        assert (_score(harness.unit), _score(harness.sccache_unit)) == before, (
            "control plane scores remain unchanged"
        )
