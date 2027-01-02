"""Drive the real sccache with the compiler shim and check each request's label.

The shim design rests on how sccache 0.14 calls its compiler, so this opt-in
check runs the real client and server over a real ``rustc`` with a private
cache directory and server socket. Run it with ``make test-sccache-host``;
the ``sccache-host`` CI job installs the pinned release and runs it.
"""

import collections.abc as cabc
import contextlib
import dataclasses as dc
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from rustup_proxy_support import make_rustup_proxy
from sccache_host import sccache_host_marks

from buildlimits import outcome_parser
from buildlimits.compiler_resolution import Resolved, resolve_compiler_may_start_proxy
from buildlimits.effects import Exit
from buildlimits.outcome_request_label import label_request
from buildlimits.request_labels import LabelSource, RequestLabels
from buildlimits.sccache import ManagedSccache

pytestmark = [
    *sccache_host_marks(),
    pytest.mark.skipif(
        shutil.which("rustc") is None, reason="a real rustc is required"
    ),
]

_SOURCE = "pub fn answer() -> u32 {\n    42\n}\n"


@dc.dataclass(frozen=True, slots=True)
class _Request:
    """One composed request and the directories it runs against."""

    group_id: str
    project: Path
    argv: tuple[str, ...]


class World:
    """A private sccache server, cache, shim root and request labeller."""

    def __init__(self, root: Path, labels: LabelSource | None = None) -> None:
        """Start a private server on a private socket and cache directory.

        Parameters
        ----------
        root : Path
            The private directory for the server, cache and shims.
        labels : LabelSource | None
            The label source, or None to record outcomes.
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
        self.labels = labels or RequestLabels(root / "runtime", os.getpid())
        self.labels.start()
        _, self.env = self.backend.compose(("rustc",), self.env)
        self._clients: list[subprocess.Popen[bytes]] = []
        self._count = 0
        # Resolve the compiler before the server exists: a failure here must
        # not leave a server running with an idle timeout of zero.
        found = resolve_compiler_may_start_proxy(("rustc",), self.env, str(root))
        assert isinstance(found, Resolved), f"rustc must resolve: {found}"
        self.rustc = found.path
        self._control("--start-server", is_checked=True)

    def _control(self, flag: str, *, is_checked: bool) -> None:
        """Run one sccache control command against the private server."""
        subprocess.run(
            [self.backend.executable, flag],
            env=self.env,
            check=is_checked,
            capture_output=True,
            timeout=60,
        )

    def close(self) -> None:
        """Kill and reap any client still running, then stop the private server."""
        for client in self._clients:
            if client.poll() is None:
                client.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                client.wait(timeout=10)
        self._control("--stop-server", is_checked=False)

    def project(self, name: str) -> Path:
        """Create a one-file library crate directory."""
        directory = self.root / name
        (directory / "src").mkdir(parents=True)
        (directory / "src" / "lib.rs").write_text(_SOURCE, encoding="utf-8")
        return directory

    def request(
        self,
        project: Path,
        *,
        extra: tuple[str, ...] = (),
        compiler: str | None = None,
        crate_type: str = "lib",
    ) -> _Request:
        """Compose one labelled request over ``project``."""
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
        return _Request(f"g{self._count}", project, argv)

    def start(
        self, request: _Request, *, stderr: int = subprocess.DEVNULL
    ) -> subprocess.Popen[bytes]:
        """Launch one request through the shim and the real client.

        Parameters
        ----------
        request : _Request
            The request to launch.
        stderr : int
            Where the client's standard error goes.
        """
        plan = self.labels.prepare_and_compose(
            request.argv, self.env, request.group_id, "/"
        )
        return self.launch(request, plan.argv, plan.env, stderr=stderr)

    def launch(
        self,
        request: _Request,
        argv: tuple[str, ...],
        env: dict[str, str],
        *,
        stderr: int,
    ) -> subprocess.Popen[bytes]:
        """Run an already composed request through the real client.

        Parameters
        ----------
        request : _Request
            The request being launched.
        argv : tuple[str, ...]
            The invocation the label source composed for it.
        env : dict[str, str]
            The environment composed with it.
        stderr : int
            Where the client's standard error goes.

        Returns
        -------
        subprocess.Popen[bytes]
            The client, which :meth:`close` reaps.
        """
        composed, env = self.backend.compose(argv, env)
        client = subprocess.Popen(  # pylint: disable=consider-using-with  # owned by close.
            list(composed),
            cwd=request.project,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=stderr,
        )
        # Registered at once, so a failed wait or a later launch cannot orphan it.
        self._clients.append(client)
        return client

    def finish(self, request: _Request, process: subprocess.Popen[bytes]) -> str:
        """Wait for one request and return its closed result."""
        code = process.wait(timeout=120)
        evidence = self.labels.take(request.group_id, Exit(code=code))
        parser = outcome_parser.parser_class(request.argv)
        if evidence is None:
            return "unlabelled"
        return label_request(parser, evidence).cache_result

    def run(self, request: _Request) -> str:
        """Run one request to completion and return its result."""
        return self.finish(request, self.start(request))


@pytest.fixture
def world(tmp_path: Path) -> cabc.Iterator[World]:
    """Provide a private sccache world and stop its server afterwards.

    Parameters
    ----------
    tmp_path : Path
        Holds the world.
    """
    instance = World(tmp_path)
    try:
        yield instance
    finally:
        instance.close()


def test_a_cold_request_is_a_miss_and_a_warm_one_is_a_hit(world: World) -> None:
    """The shim sees a compile call only when sccache really compiled."""
    project = world.project("one")

    first = world.run(world.request(project))
    second = world.run(world.request(project))

    assert (first, second) == ("miss", "hit"), (first, second)


def test_concurrent_requests_in_separate_directories_are_labelled_apart(
    world: World,
) -> None:
    """Warm and cold requests running together each get their own label."""
    projects = [world.project(f"p{index}") for index in range(4)]
    for warm in projects[:2]:
        assert world.run(world.request(warm)) == "miss", "warming compiles once"

    requests = [world.request(project) for project in projects]
    processes = [world.start(request) for request in requests]
    results = list(map(world.finish, requests, processes, strict=True))

    assert results == ["hit", "hit", "miss", "miss"], results


def test_an_unreadable_cache_entry_falls_back_to_a_compile_miss(world: World) -> None:
    """A decompress failure makes sccache compile, which the shim reports."""
    project = world.project("one")
    assert world.run(world.request(project)) == "miss", "the entry is stored"
    for path in Path(world.env["SCCACHE_DIR"]).rglob("*"):
        if path.is_file():
            path.write_bytes(b"not a cache entry")

    result = world.run(world.request(project))

    assert result == "miss", "the failed extraction ran the compiler"


@pytest.mark.parametrize(
    ("extra", "crate_type"),
    [(("-C", "incremental=incr"), "lib"), ((), "bin")],
    ids=["incremental", "bin"],
)
def test_requests_sccache_cannot_cache_are_classified_from_the_argv(
    world: World, extra: tuple[str, ...], crate_type: str
) -> None:
    """The client compiles these itself, so the argv decides, never a miss."""
    project = world.project("one")
    (project / "src" / "lib.rs").write_text("fn main() {}\n", encoding="utf-8")

    result = world.run(world.request(project, extra=extra, crate_type=crate_type))

    assert result == "declined", result


def test_a_rustup_proxy_is_never_wrapped(world: World, tmp_path: Path) -> None:
    """The request keeps its own argv and counts a fallback, with no shim."""
    proxy = make_rustup_proxy(tmp_path / "proxy")
    request = world.request(world.project("one"), compiler=str(proxy))

    plan = world.labels.prepare_and_compose(
        request.argv, world.env, request.group_id, "/"
    )

    assert not plan.is_labelled, "a proxy is left to the counter window"
    assert plan.argv == request.argv, "the argv is untouched"
    assert world.labels.fallbacks == {"shim_is_proxy": 1}, world.labels.fallbacks
