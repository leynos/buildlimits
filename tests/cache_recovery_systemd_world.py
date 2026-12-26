"""Scenario world for the opt-in systemd cache-recovery acceptance tests."""

import contextlib
import os
import subprocess
import sys
from pathlib import Path

from harness_units import manager_env
from systemd_harness import Harness, HarnessOptions, kill_group, wait_for


class RecoveryWorld:
    """One isolated cached supervisor and the requesters it admits.

    Every build gets its own jobserver FIFO, held open read-write by this
    world. The fixture cache blocks acquiring that FIFO before it spawns its
    compiler, so an empty FIFO *is* the pre-spawn wait and the fixture's own
    ``.waiting`` marker proves the wait is armed. Most scenarios use the
    ``manual`` recovery policy; one selects ``starved`` before start to check
    automatic progress once demand arrives.
    """

    def __init__(self, pool_backend: str = "guildmaster") -> None:
        """Create only fixture ownership; units start in the scenario."""
        self.harness = Harness(
            2,
            cached=True,
            options=HarnessOptions(cache_recovery="manual", pool_backend=pool_backend),
        )
        self.fifos: list[Path] = []
        self.holders: list[int] = []
        self.processes: list[subprocess.Popen[bytes]] = []
        self.cancelled: list[subprocess.Popen[bytes]] = []
        self.queued: subprocess.Popen[bytes] | None = None
        self.recovered: subprocess.CompletedProcess[str] | None = None

    def start_waiting_build(self, script: str = "true") -> subprocess.Popen[bytes]:
        """Start a cached build that stops in the pre-spawn jobserver wait.

        The FIFO is created and held read-write here, so a blocking acquire
        can only be the intended wait. The fixture server writes the
        ``.waiting`` marker after it accepts the request and immediately
        before that blocking read, so a written marker means this build has
        been admitted and no compiler has spawned for it.

        Parameters
        ----------
        script : str
            The shell script the cache runs as its server-side compiler. The
            default exits at once; a blocking script keeps a visible compiler
            tree after the client is killed.

        Returns
        -------
        subprocess.Popen[bytes]
            The admitted adapter, still waiting on the cache's jobserver.
        """
        jobserver = self.harness.work / f"jobserver-{len(self.fifos)}"
        os.mkfifo(jobserver)
        self.holders.append(os.open(jobserver, os.O_RDWR))
        self.fifos.append(jobserver)
        process = self.harness.compile(
            script, env={"FAKE_SCCACHE_JOBSERVER": str(jobserver)}
        )
        self.processes.append(process)
        marker = Path(f"{jobserver}.waiting")
        assert wait_for(marker.exists), self.harness.journal()
        return process

    def release_jobserver(self, index: int = 0) -> None:
        """Hand one jobserver slot to an accepted request so its compiler spawns.

        Parameters
        ----------
        index : int
            The build's jobserver, in the order the builds were started.

        Raises
        ------
        AssertionError
            If the build index has no jobserver.
        """
        if index >= len(self.holders):
            msg = "the build has no jobserver"
            raise AssertionError(msg)
        os.write(self.holders[index], b" ")

    def recover(self) -> subprocess.CompletedProcess[str]:
        """Run the operator's own recovery command against this supervisor.

        Returns
        -------
        subprocess.CompletedProcess[str]
            The finished command, also kept as ``recovered``.
        """
        self.recovered = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import sys; from buildlimits.recover_cli import main; "
                    "sys.exit(main(['--wait', '--wait-timeout', '240']))"
                ),
            ],
            env=self.harness.env,
            capture_output=True,
            text=True,
            check=False,
            timeout=300,
        )
        return self.recovered

    def cache_active(self) -> bool:
        """Report whether the fixture cache's unit is active.

        Returns
        -------
        bool
            Whether the manager currently reports the isolated cache active.
        """
        return (
            subprocess.run(
                [
                    "/usr/bin/systemctl",
                    "--user",
                    "is-active",
                    "--quiet",
                    self.harness.sccache_unit,
                ],
                check=False,
                env=manager_env(),
                timeout=30,
            ).returncode
            == 0
        )

    def stop_cache(self) -> None:
        """Stop the fixture cache's unit, as the transaction's own stop does."""
        self.harness.stop_sccache()
        assert wait_for(lambda: not self.cache_active(), timeout=30), (
            self.harness.journal()
        )

    def start_cache(self) -> None:
        """Ask the manager to start the fixture cache's unit."""
        subprocess.run(
            ["/usr/bin/systemctl", "--user", "start", self.harness.sccache_unit],
            check=False,
            env=manager_env(),
            timeout=30,
        )

    def close(self) -> None:
        """Stop owned units, then reap processes and release held FIFOs."""
        self.harness.close()
        for process in self.processes:
            if process.poll() is None:
                kill_group(process)
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=30)
        for descriptor in self.holders:
            with contextlib.suppress(OSError):
                os.close(descriptor)
        self.holders = []
