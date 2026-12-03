"""What Trucker mode means by "the client works", and what health may run.

Trucker exposes neither a version command nor a JSON statistics document, so
health cannot ask the binary what it is. It resolves the configured client,
checks the store under the cache home it will give the group, and runs the
client's bounded usage path. That probe proves the file can run and presents
the command surface this backend was written against without reading the store
or starting a collection.

These tests pin each part, including the ones that must *not* happen: health
never runs ``stats`` or ``gc``, never passes Trucker's internal helper
variables through, and never accepts a binary that merely exits with the right
status.
"""

import os
import shlex
import time
from pathlib import Path

import pytest

from buildlimits.cache_paths import resolved_client, xdg_cache_home
from buildlimits.trucker import (
    STATUS_TIMEOUT_SECONDS,
    USAGE_STATUS,
    Trucker,
    TruckerHealthError,
)


def _launcher(directory: Path, *, name: str = "trucker") -> Path:
    """Write a client that answers the supported usage path immediately.

    It is a shell script rather than the Python fixture so that the bounded
    probe measures the release's own answer, not an interpreter's start-up
    under a loaded test run.
    """
    path = directory / name
    path.write_text(
        "#!/bin/sh\n"
        "printf 'usage: RUSTC_WRAPPER=trucker\\n' >&2\n"
        f"exit {USAGE_STATUS}\n",
        encoding="ascii",
    )
    path.chmod(0o755)
    return path


def _script(directory: Path, body: str, *, name: str = "trucker") -> Path:
    """Write a stand-in client and make it runnable."""
    path = directory / name
    path.write_text(body, encoding="ascii")
    path.chmod(0o755)
    return path


def _client_and_home(tmp_path: Path, *, directory: bool = True) -> tuple[str, Path]:
    """Write the launcher and return its path with a cache home.

    Returns
    -------
    tuple[str, Path]
        The launcher path and ``tmp_path/cache``, created as a directory when
        ``directory`` is true.
    """
    client = _launcher(tmp_path)
    cache_home = tmp_path / "cache"
    if directory:
        cache_home.mkdir()
    return str(client), cache_home


def _unavailable(trucker: Trucker) -> str:
    """Require health to fail and return the bounded stage it named.

    Returns
    -------
    str
        The stage carried by the raised :class:`TruckerHealthError`.
    """
    with pytest.raises(TruckerHealthError) as raised:
        trucker.is_reachable()
    return raised.value.stage


def test_a_bare_name_is_resolved_on_the_supervisors_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A name health resolves is the file the group runs."""
    client = _launcher(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path))
    cache_home = tmp_path / "cache"
    cache_home.mkdir()

    trucker = Trucker("trucker", cache_home=cache_home)
    argv, _env = trucker.compose(("/t/rustc", "-vV"), {})

    assert trucker.is_reachable(), "the client resolves and answers its usage"
    assert argv[0] == str(client), (
        "a bare name must become the file health probed, or the launch searches again"
    )


def test_a_relative_path_entry_resolves_to_an_absolute_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A relative PATH entry cannot compose a client the build cannot find."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    client = _launcher(bindir)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", "bin")

    resolved = resolved_client("trucker")

    assert resolved == str(client), "the resolved client is the file in bin"
    assert Path(str(resolved)).is_absolute(), (
        "a relative PATH entry must not leave a relative client in the group"
    )


def test_the_default_cache_home_is_pinned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A later environment change cannot select a store health never saw."""
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    monkeypatch.setenv("XDG_CACHE_HOME", str(first))
    monkeypatch.delenv("HOME", raising=False)

    trucker = Trucker("trucker")
    monkeypatch.setenv("XDG_CACHE_HOME", str(second))
    _argv, env = trucker.compose(("/t/rustc",), {})

    assert trucker.store_dir() == first / "trucker", (
        "health and composition share the store resolved at construction"
    )
    assert env["XDG_CACHE_HOME"] == str(first), (
        "the group is not given a store the health check never saw"
    )


def test_a_client_installed_after_startup_is_picked_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed startup resolution is retried, not frozen until restarted."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    cache_home = tmp_path / "cache"
    cache_home.mkdir()
    monkeypatch.setenv("PATH", str(tmp_path))

    trucker = Trucker("trucker", cache_home=cache_home)
    assert _unavailable(trucker) == "client_unresolved", (
        "the client is not installed yet"
    )

    _launcher(bindir)
    monkeypatch.setenv("PATH", str(bindir))

    assert trucker.is_reachable(), "the next health poll resolves the new client"


def test_composition_runs_the_client_health_resolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A later PATH change cannot swap the file the group runs."""
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    first_client = _launcher(first)
    _launcher(second)
    cache_home = tmp_path / "cache"
    cache_home.mkdir()
    monkeypatch.setenv("PATH", str(first))

    trucker = Trucker("trucker", cache_home=cache_home)
    monkeypatch.setenv("PATH", str(second))
    argv, _env = trucker.compose(("/t/rustc",), {})

    assert argv[0] == str(first_client), (
        "composition must not resolve a different file from the one health saw"
    )


def test_a_name_that_does_not_resolve_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A client the supervisor cannot find is a health failure, not a crash."""
    monkeypatch.setenv("PATH", str(tmp_path))
    cache_home = tmp_path / "cache"
    cache_home.mkdir()

    assert _unavailable(Trucker("trucker", cache_home=cache_home)) == (
        "client_unresolved"
    ), "a missing client is unavailable"


def test_a_client_that_is_not_executable_is_unavailable(tmp_path: Path) -> None:
    """The configured file exists but cannot be run, so no group may use it."""
    client, cache_home = _client_and_home(tmp_path)
    Path(client).chmod(0o644)

    assert _unavailable(Trucker(client, cache_home=cache_home)) == (
        "client_unresolved"
    ), "a file the supervisor cannot execute is not a usable client"


def test_a_client_that_cannot_execute_is_unavailable(tmp_path: Path) -> None:
    """A file with the execute bit but no valid program fails at the probe."""
    client, cache_home = _client_and_home(tmp_path)
    Path(client).write_text("not a program\n", encoding="ascii")

    assert _unavailable(Trucker(client, cache_home=cache_home)) == "probe_failed", (
        "a file the kernel cannot execute is not a usable client"
    )


def test_an_unusable_store_is_unavailable(tmp_path: Path) -> None:
    """A cache home that cannot hold the store reads as unavailable."""
    client, cache_home = _client_and_home(tmp_path, directory=False)
    cache_home.write_text("not a directory", encoding="ascii")

    assert _unavailable(Trucker(client, cache_home=cache_home)) == "store_unwritable", (
        "a store that cannot be created makes the cache unavailable"
    )


def test_health_checks_the_store_under_the_cache_home(tmp_path: Path) -> None:
    """The checked path is ``<home>/trucker``, not the home itself."""
    client = _launcher(tmp_path)
    cache_home = tmp_path / "cache"
    cache_home.mkdir()
    (cache_home / "trucker").write_text("not a directory", encoding="ascii")

    trucker = Trucker(str(client), cache_home=cache_home)

    assert trucker.store_dir() == cache_home / "trucker", (
        "Trucker appends its own store directory to the cache home"
    )
    assert _unavailable(trucker) == "store_unwritable", (
        "the file where the store must be is not a writable store"
    )


@pytest.mark.parametrize(
    ("body", "why"),
    [
        ("#!/bin/sh\nexit 0\n", "a zero exit proves only that something ran"),
        (
            f"#!/bin/sh\nprintf '%s\\n' 'not the usage' >&2\nexit {USAGE_STATUS}\n",
            "the right status without the supported usage text proves nothing",
        ),
        (
            "#!/bin/sh\nprintf '%s\\n' 'usage: RUSTC_WRAPPER=trucker'\nexit 0\n",
            "the usage text on the wrong stream and status proves nothing",
        ),
    ],
    ids=["silent-success", "wrong-text", "wrong-status"],
)
def test_a_client_that_does_not_answer_usage_is_unavailable(
    tmp_path: Path, body: str, why: str
) -> None:
    """Only the supported usage answer accepts the configured binary."""
    client = _script(tmp_path, body)
    cache_home = tmp_path / "cache"
    cache_home.mkdir()

    assert _unavailable(Trucker(str(client), cache_home=cache_home)) == (
        "usage_mismatch"
    ), why


def test_the_probe_is_bounded(tmp_path: Path) -> None:
    """A wedged binary cannot stop an admission cycle or a status query."""
    client = _script(tmp_path, "#!/bin/sh\nexec sleep 300\n")
    cache_home = tmp_path / "cache"
    cache_home.mkdir()

    started = time.monotonic()
    with pytest.raises(TruckerHealthError) as raised:
        Trucker(str(client), cache_home=cache_home).is_reachable()
    elapsed = time.monotonic() - started

    assert raised.value.stage == "probe_timeout", (
        "a probe that never answers is not a usable client"
    )
    assert elapsed < STATUS_TIMEOUT_SECONDS + 5.0, (
        f"the probe returned in {elapsed:.1f}s, so it is bounded by its own "
        f"{STATUS_TIMEOUT_SECONDS}s timeout"
    )


def test_the_probe_runs_the_client_without_arguments(tmp_path: Path) -> None:
    """Health must not run ``stats``, ``gc`` or a version command."""
    recorded = tmp_path / "argv"
    client = _script(
        tmp_path,
        "#!/bin/sh\n"
        f'printf "%s" "$#" > {shlex.quote(str(recorded))}\n'
        "printf 'usage: RUSTC_WRAPPER=trucker\\n' >&2\n"
        f"exit {USAGE_STATUS}\n",
    )
    cache_home = tmp_path / "cache"
    cache_home.mkdir()

    assert Trucker(str(client), cache_home=cache_home).is_reachable(), (
        "the supported usage answer is accepted"
    )
    assert recorded.read_text(encoding="ascii") == "0", (
        "the probe must not assume a statistics, collection or version command"
    )


def test_the_probe_drops_truckers_internal_helper_variables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A leaked helper variable must not turn the probe into a reader or linker."""
    client = _script(
        tmp_path,
        "#!/bin/sh\n"
        'if [ -n "${TRUCKER_READ:-}" ] || [ -n "${TRUCKER_LINKER:-}" ]; then exit 0; fi\n'
        "printf 'usage: RUSTC_WRAPPER=trucker\\n' >&2\n"
        f"exit {USAGE_STATUS}\n",
    )
    cache_home = tmp_path / "cache"
    cache_home.mkdir()
    monkeypatch.setenv("TRUCKER_READ", "a-file")
    monkeypatch.setenv("TRUCKER_LINKER", "cc\n/w\n/s")

    assert Trucker(str(client), cache_home=cache_home).is_reachable(), (
        "the probe sanitizes variables Trucker sets only for its own helpers"
    )


def test_an_unset_cache_home_follows_xdg_then_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The supervisor's own cache home is pinned into the group."""
    client = _launcher(tmp_path)
    xdg = tmp_path / "xdg"
    xdg.mkdir()
    monkeypatch.setenv("XDG_CACHE_HOME", str(xdg))
    monkeypatch.delenv("HOME", raising=False)

    trucker = Trucker(str(client))
    argv, env = trucker.compose(("/t/rustc",), {})

    assert trucker.is_reachable(), "the XDG home is writable"
    assert env["XDG_CACHE_HOME"] == str(xdg), (
        "the group is given the home health resolved"
    )
    assert trucker.store_dir() == xdg / "trucker", "the store lives under the XDG home"
    assert argv[0] == str(client), "the group runs the probed client"

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.delenv("XDG_CACHE_HOME")
    monkeypatch.setenv("HOME", str(home))

    fallback = Trucker(str(client))
    assert fallback.is_reachable(), "the HOME fallback is writable"
    assert fallback.store_dir() == home / ".cache" / "trucker", (
        "the HOME fallback is the documented store"
    )


def test_without_an_absolute_cache_home_the_client_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Health cannot name a store, so it must not approve composition."""
    client = _launcher(tmp_path)
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    monkeypatch.delenv("HOME", raising=False)

    trucker = Trucker(str(client))

    assert trucker.store_dir() is None, "no home means no store to check"
    assert _unavailable(trucker) == "store_unresolved", (
        "composing a group whose store health cannot name would be unchecked"
    )


def test_a_relative_cache_home_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A relative value would resolve differently in health and in a build."""
    client = Path("/bin/true")
    monkeypatch.setenv("XDG_CACHE_HOME", "relative")

    assert xdg_cache_home(None, os.environ) is None, (
        "a relative XDG_CACHE_HOME is not an addressable store"
    )
    assert xdg_cache_home(Path("relative"), {}) is None, (
        "a relative configured home is refused for the same reason"
    )
    assert _unavailable(Trucker(str(client), cache_home=Path("relative"))) == (
        "store_unresolved"
    ), "the refusal reaches health"


def test_the_configured_cache_home_reaches_every_group(
    tmp_path: Path,
) -> None:
    """A configured home overrides the supervisor's environment."""
    configured = tmp_path / "configured"
    configured.mkdir()

    _argv, env = Trucker("/managed/trucker", cache_home=configured).compose(
        ("/t/rustc",), {"XDG_CACHE_HOME": "/caller"}
    )

    assert env["XDG_CACHE_HOME"] == str(configured), (
        "a written cache home is the one health checks and groups use"
    )
