"""A private real-sccache world that composes requests through their shim.

Shared by the opt-in host checks that drive the real sccache client and server
over a real ``rustc`` with a private cache directory and server socket.
"""

import dataclasses as dc
import os
import shutil

# ruff: ignore[suspicious-subprocess-import] - fixed argv, no shell.
import subprocess
import typing as typ

from buildlimits import outcome_parser
from buildlimits.compiler_resolution import concrete_compiler
from buildlimits.effects import Exit
from buildlimits.outcome_request_label import label_request
from buildlimits.request_labels import RequestLabels
from buildlimits.sccache import ManagedSccache

if typ.TYPE_CHECKING:
    from pathlib import Path

SOURCE = "pub fn answer() -> u32 {\n    42\n}\n"


@dc.dataclass(frozen=True, slots=True)
class Request:
    """One composed request and the directories it runs against."""

    group_id: str
    project: Path
    argv: tuple[str, ...]


class World:
    """A private sccache server, cache, shim root and request labeller."""

    def __init__(
        self,
        root: Path,
        labels: RequestLabels | None = None,
    ) -> None:
        """Start a private server on a private socket and cache directory.

        Parameters
        ----------
        root : Path
            The directory that owns the cache, socket and runtime state.
        labels : RequestLabels | None
            The shim composer; a recording one over ``root`` by default.

        Raises
        ------
        RuntimeError
            If ``rustc`` does not resolve to a concrete compiler.
        """
        self.root = root
        self.env = {
            "PATH": os.environ["PATH"],
            "HOME": os.environ.get("HOME", str(root)),
            "SCCACHE_DIR": str(root / "cache"),
            "SCCACHE_IDLE_TIMEOUT": "0",
        }
        self.backend = ManagedSccache(
            "unit.service",
            root / "s.sock",
            executable=shutil.which("sccache") or "sccache",
        )
        self.labels = labels or RequestLabels(root / "runtime")
        _, self.env = self.backend.compose(("rustc",), self.env)
        self._control("--start-server", is_checked=True)
        found = concrete_compiler(("rustc",), self.env, str(root))
        if found is None:
            message = "rustc must resolve to a concrete compiler"
            raise RuntimeError(message)
        self.rustc = found
        self._count = 0

    def _control(self, flag: str, *, is_checked: bool) -> None:
        """Run one sccache control command against the private server."""
        subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv.
            [self.backend.executable, flag],
            env=self.env,
            check=is_checked,
            capture_output=True,
            timeout=60,
        )

    def close(self) -> None:
        """Stop the private server."""
        self._control("--stop-server", is_checked=False)

    def project(self, name: str) -> Path:
        """Create a one-file library crate directory.

        Returns
        -------
        Path
            The crate's directory.
        """
        directory = self.root / name
        (directory / "src").mkdir(parents=True)
        (directory / "src" / "lib.rs").write_text(SOURCE, encoding="utf-8")
        return directory

    def request(
        self,
        project: Path,
        *,
        extra: tuple[str, ...] = (),
        compiler: str | None = None,
        crate_type: str = "lib",
    ) -> Request:
        """Compose one labelled request over ``project``.

        Returns
        -------
        Request
            The request, with a fresh output directory and group identifier.
        """
        self._count += 1
        out = project / f"out{self._count}"
        out.mkdir()
        argv = (
            compiler or self.rustc,
            "--crate-name",
            "demo",
            "--edition=2021",
            "src/lib.rs",
            "--crate-type",
            crate_type,
            "--emit=dep-info,metadata,link",
            "-C",
            "metadata=demo",
            "--out-dir",
            str(out),
            *extra,
        )
        return Request(f"g{self._count}", project, argv)

    def start(self, request: Request) -> subprocess.Popen[bytes]:
        """Launch one request through the shim and the real client.

        Returns
        -------
        subprocess.Popen[bytes]
            The running client, reaped by :meth:`finish`.
        """
        plan = self.labels.compose(request.argv, self.env, request.group_id)
        composed, env = self.backend.compose(plan.argv, plan.env)
        return subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv.  # pylint: disable=consider-using-with  # reaped by finish.
            list(composed),
            cwd=request.project,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def finish(self, request: Request, process: subprocess.Popen[bytes]) -> str:
        """Wait for one request and return its closed result.

        Returns
        -------
        str
            The cache result, or ``unlabelled`` when the source has no evidence.
        """
        code = process.wait(timeout=120)
        evidence = self.labels.collect(request.group_id, Exit(code=code))
        parser = outcome_parser.parser_class(request.argv)
        if evidence is None:
            return "unlabelled"
        return label_request(parser, evidence).cache_result

    def run(self, request: Request) -> str:
        """Run one request to completion and return its result.

        Returns
        -------
        str
            The cache result, as :meth:`finish` reports it.
        """
        return self.finish(request, self.start(request))
