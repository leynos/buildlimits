"""Harness-owned runtime units exercise the production cache readiness order.

Static UUID-named units let startup inspect an inactive, loaded cache service
before Type=notify releases its start job. This fixture manages only its own
units and files; compiler token and request ownership stay with the harness.
"""

import os
import subprocess  # ruff: ignore[suspicious-subprocess-import] - fixed fixture argv, never a shell.
import sys
import typing as typ
from pathlib import Path
from string import Template

from buildlimits import setup_cli

if typ.TYPE_CHECKING:
    from systemd_harness import Harness


def _exec_path(path: Path) -> str:
    """Quote a known executable path in systemd's unit syntax.

    Returns
    -------
    str
        Quoted path with literal percent, slash and quote escapes.
    """
    escaped = str(path).replace("%", "%%").replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _wrapper(
    path: Path,
    argv: list[str],
    environment: dict[str, str],
    path_prefix: Path | None = None,
) -> None:
    """Write a fixture launcher using Python argv, without a shell expansion.

    ``path_prefix`` puts a directory of shims ahead of the unit's own ``PATH``,
    so a scenario can stand in for a command the supervisor looks up by name.
    """
    prefix = (
        ""
        if path_prefix is None
        else f"os.environ['PATH'] = {str(path_prefix)!r} + ':' + os.environ['PATH']\n"
    )
    path.write_text(
        f"#!{sys.executable}\nimport os\n"
        f"os.environ.update({environment!r})\n{prefix}"
        f"os.execv({sys.executable!r}, {argv!r})\n"
    )
    path.chmod(0o700)


def _adapt_unit(text: str, replacements: dict[str, str]) -> Template:
    """Ensure every fixture substitution still matches one production directive.

    Returns
    -------
    Template
        The isolated unit template.

    Raises
    ------
    AssertionError
        If a production directive changed or is ambiguous.
    """
    for original, replacement in replacements.items():
        if text.count(original) != 1:
            message = f"Expected exactly one occurrence of {original!r} in unit"
            raise AssertionError(message)
        text = text.replace(original, replacement)
    return Template(text)


def supervisor_unit_text(
    *, sccache_unit: str, parent_slice: str, exec_start: str, limits: str = ""
) -> str:
    """Render the isolated supervisor unit, mirroring the role template.

    The directives the graceful restart relies on are the role's own and must
    not be varied here: ``Type=notify`` so ``systemctl restart`` returns when
    the new supervisor is ready, ``TimeoutStopSec=infinity`` so that systemd
    never kills a supervisor that is waiting for running groups,
    ``KillMode=mixed`` so that a stop signals only the supervisor and never the
    ``busctl`` or ``systemctl`` helper it is running at that moment, and
    ``Restart=always`` with ``RestartPreventExitStatus=2`` so only a refusal that
    needs an operator stays down. Only the timeouts that bound start-up are
    shortened for the fixture.

    Returns
    -------
    str
        The unit file text.
    """
    asset = (
        Path(setup_cli.__file__).with_name("units") / "buildlimits-supervisor.service"
    )
    text = asset.read_text(encoding="utf-8")
    # The fixture wrapper supplies its own config and owns the test slice.
    return _adapt_unit(
        text,
        {
            "buildlimits-compilers.slice ": "",
            "After=buildlimits-compilers.slice": "",
            "buildlimits.slice": parent_slice,
            "TimeoutStartSec=180": "TimeoutStartSec=30",
            " --require-config --config $config": "",
            "[Install]": limits + "[Install]",
        },
    ).substitute(cache_unit=sccache_unit, supervisor=exec_start)


def cache_unit_text(
    *,
    supervisor_unit: str,
    parent_slice: str,
    runtime: Path,
    exec_start: str,
) -> str:
    """Render the isolated managed-cache unit, mirroring the role template.

    The cache is deliberately not bound to the supervisor: it is ordered after
    it and held down by the restart barrier, so a supervisor restart never
    stops or restarts it implicitly. Start-up stops a live cache itself, under
    that barrier. The barrier and the cache's socket live in ``runtime``.

    Returns
    -------
    str
        The unit file text.
    """
    asset = Path(setup_cli.__file__).with_name("units") / "buildlimits-sccache.service"
    text = asset.read_text(encoding="utf-8")
    # The fake server must remain stopped after an intentional failure.
    return _adapt_unit(
        text,
        {
            "buildlimits-supervisor.service": supervisor_unit,
            "buildlimits.slice": parent_slice,
            "!%t/buildlimits/cache-recovery": f"!{runtime}/cache-recovery",
            "SCCACHE_SERVER_UDS=%t/buildlimits": f"SCCACHE_SERVER_UDS={runtime}",
            "0700 %t/buildlimits": f"0700 {runtime}",
            "-f %t/buildlimits": f"-f {runtime}",
            "Restart=always": "Restart=no",
        },
    ).substitute(server=exec_start)


class CachedUnits:
    """Install isolated supervisor/cache units with a readiness dependency.

    Parameters
    ----------
    harness : Harness
        The owner of the unique unit names, runtime and compiler pool.
    environment : dict[str, str]
        Command environment selecting the harness's reachable user manager.
    """

    def __init__(self, harness: Harness, environment: dict[str, str]) -> None:
        """Remember the owner without installing or starting any unit."""
        self.harness = harness
        self.environment = environment
        self.paths: list[Path] = []

    def _run(self, *arguments: str) -> None:
        """Run one bounded manager command for this fixture."""
        subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - owned fixture units and fixed argv.
            ["/usr/bin/systemctl", "--user", *arguments],
            env=self.environment,
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )

    def _install_file(self, name: str, text: str) -> None:
        """Create a unique runtime unit without replacing an existing file."""
        directory = Path(f"/run/user/{os.getuid()}/systemd/user")
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / name
        with path.open("x", encoding="utf-8") as output:
            self.paths.append(path)
            output.write(text)

    def install(self, supervisor: list[str], server: list[str]) -> None:
        """Install loaded, inactive units before admission checks old work.

        Parameters
        ----------
        supervisor : list[str]
            The isolated supervisor's Python executable and arguments.
        server : list[str]
            The isolated fake cache server's Python executable and arguments.
        """
        harness = self.harness
        python_path = {
            "PYTHONPATH": os.environ.get("PYTHONPATH", ""),
            "XDG_STATE_HOME": str(harness.state_home),
        }
        ready = harness.runtime / "supervisor-launch.py"
        cache = harness.runtime / "cache-launch.py"
        _wrapper(ready, supervisor, python_path, harness.path_prefix)
        _wrapper(
            cache,
            server,
            {
                **python_path,
                "SCCACHE_SERVER_UDS": str(harness.runtime / "sccache.sock"),
            },
        )
        limits = (
            ""
            if harness.nofile is None
            else f"LimitNOFILE={harness.nofile[0]}:{harness.nofile[1]}\n"
        )
        self._install_file(
            harness.parent_slice,
            "[Unit]\nDescription=Isolated admission fixture\n[Slice]\n",
        )
        # A later assignment wins in a unit file, so a scenario can stand in for a
        # host whose unit carries a different kill mode than the contract's.
        if harness.kill_mode is not None:
            limits += f"KillMode={harness.kill_mode}\n"
        self._install_file(
            harness.unit,
            supervisor_unit_text(
                sccache_unit=harness.sccache_unit,
                parent_slice=harness.parent_slice,
                exec_start=_exec_path(ready),
                limits=limits,
            ),
        )
        self._install_file(
            harness.sccache_unit,
            cache_unit_text(
                supervisor_unit=harness.unit,
                parent_slice=harness.parent_slice,
                runtime=harness.runtime,
                exec_start=_exec_path(cache),
            ),
        )
        self._run("daemon-reload")

    def start(self) -> None:
        """Start admission; systemd orders the cache after its READY message."""
        self._run("start", self.harness.unit)

    def close(self) -> None:
        """Remove only owned unit files after the harness has stopped its units."""
        for path in tuple(self.paths):
            path.unlink(missing_ok=True)
            self.paths.remove(path)
        self._run("daemon-reload")
