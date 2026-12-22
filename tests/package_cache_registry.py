"""A loopback sparse registry and projects for package-cache lock scenarios.

A directory or ``local-registry`` source takes no package-cache lock, so it
cannot show the lock's span. A sparse registry served over loopback HTTP makes
Cargo resolve and download the way it does against crates.io, with no
traffic leaving the host (issue #115).
"""

import contextlib
import functools
import hashlib
import http.server
import io
import json
import tarfile
import threading
import typing as typ

CRATE_NAME = "lockdep"
CRATE_VERSION = "1.0.0"
SERVER_JOIN_SECONDS = 10
CLIENT_IDLE_SECONDS = 5


def _crate_archive() -> bytes:
    """Build the gzip tarball Cargo downloads for the one registry crate.

    Returns
    -------
    bytes
        A ``.crate`` archive with a manifest and an empty library.
    """
    prefix = f"{CRATE_NAME}-{CRATE_VERSION}"
    manifest = (
        f'[package]\nname = "{CRATE_NAME}"\nversion = "{CRATE_VERSION}"\n'
        'edition = "2021"\n'
    )
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, text in (
            (f"{prefix}/Cargo.toml", manifest),
            (f"{prefix}/src/lib.rs", "pub fn value() -> u8 { 1 }\n"),
        ):
            payload = text.encode()
            member = tarfile.TarInfo(name)
            member.size = len(payload)
            archive.addfile(member, io.BytesIO(payload))
    return buffer.getvalue()


def _write_registry_files(root: Path, port: int) -> None:
    """Write the sparse index, its ``config.json`` and the crate download."""
    archive = _crate_archive()
    crates = root / "crates"
    crates.mkdir(parents=True)
    (crates / f"{CRATE_NAME}-{CRATE_VERSION}.crate").write_bytes(archive)
    # Sparse index paths shard on the name: ``lo/ck/lockdep`` for it.
    entry = root / "index" / CRATE_NAME[:2] / CRATE_NAME[2:4] / CRATE_NAME
    entry.parent.mkdir(parents=True)
    entry.write_text(
        json.dumps({
            "name": CRATE_NAME,
            "vers": CRATE_VERSION,
            "deps": [],
            "cksum": hashlib.sha256(archive).hexdigest(),
            "features": {},
            "yanked": False,
        })
        + "\n"
    )
    download = f"http://127.0.0.1:{port}/crates/{{crate}}-{{version}}.crate"
    (root / "index" / "config.json").write_text(json.dumps({"dl": download}))


if typ.TYPE_CHECKING:
    from pathlib import Path


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    """Serve the registry tree without logging each request to stderr."""

    # Leaving the registry waits for request threads, so a client that sends
    # nothing must not hold one for ever.
    timeout = CLIENT_IDLE_SECONDS

    @typ.override
    def log_message(self, format: str, *args: object) -> None:
        """Drop request logging; the tests assert on Cargo's own output."""
        del format, args


class LoopbackRegistry(contextlib.AbstractContextManager["LoopbackRegistry"]):
    """Serve a one-crate sparse registry on an ephemeral loopback port.

    Parameters
    ----------
    root : Path
        Empty directory the registry tree is written into.
    handler_class : type[QuietHandler]
        The request handler; a test substitutes one to control its timing.

    Examples
    --------
    Point a Cargo home at the registry::

        with LoopbackRegistry(tmp_path / "registry") as registry:
            registry.configure_cargo_home(tmp_path / "cargo-home")
    """

    def __init__(
        self, root: Path, handler_class: type[QuietHandler] = QuietHandler
    ) -> None:
        """Remember ``root``; nothing is written or bound until ``__enter__``."""
        self._root = root
        self._handler_class = handler_class
        self._owned = contextlib.ExitStack()
        self.port = 0
        """The loopback port; zero until the registry is entered."""

    def __enter__(self) -> typ.Self:
        """Bind the listener, write the registry tree and start serving.

        Python does not call ``__exit__`` when this method raises, so a local
        stack owns the listener until the serving thread is running.

        Returns
        -------
        LoopbackRegistry
            This registry, already serving.
        """
        handler = functools.partial(self._handler_class, directory=str(self._root))
        with contextlib.ExitStack() as entering:
            server = entering.enter_context(
                http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
            )
            # ``server_close`` joins only non-daemon request threads; a daemon
            # one can still hold its connection's socket after the exit.
            server.daemon_threads = False
            port = int(server.server_address[1])
            _write_registry_files(self._root, port)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            # ``shutdown`` waits for the serving loop, so it would hang if it
            # were registered before the thread had started.
            entering.callback(thread.join, timeout=SERVER_JOIN_SECONDS)
            entering.callback(server.shutdown)
            self._owned = entering.pop_all()
        self.port = port
        return self

    def __exit__(self, *exc_info: object) -> None:
        """Stop serving, join every thread and release the sockets."""
        del exc_info
        self._owned.close()

    @property
    def index_url(self) -> str:
        """The ``sparse+`` URL Cargo's source replacement points at."""
        return f"sparse+http://127.0.0.1:{self.port}/index/"

    def configure_cargo_home(self, cargo_home: Path) -> None:
        """Replace crates.io with this registry inside a private Cargo home.

        Parameters
        ----------
        cargo_home : Path
            The isolated ``CARGO_HOME`` that owns the package-cache lock.
        """
        cargo_home.mkdir(exist_ok=True)
        (cargo_home / "config.toml").write_text(
            '[source.crates-io]\nreplace-with = "loopback"\n\n'
            f'[source.loopback]\nregistry = "{self.index_url}"\n\n'
            "[net]\nretry = 0\n"
        )


def registry_project(directory: Path, name: str) -> Path:
    """Write a library crate that depends on the registry crate.

    Parameters
    ----------
    directory : Path
        Empty directory for the crate; it has no ``Cargo.lock``.
    name : str
        Cargo package name.

    Returns
    -------
    Path
        The crate's manifest.
    """
    (directory / "src").mkdir(parents=True)
    manifest = directory / "Cargo.toml"
    manifest.write_text(
        f'[package]\nname = "{name}"\nversion = "0.0.0"\nedition = "2021"\n'
        f'\n[dependencies]\n{CRATE_NAME} = "1"\n'
    )
    (directory / "src" / "lib.rs").write_text("")
    return manifest
