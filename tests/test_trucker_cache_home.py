"""How Trucker mode resolves the cache home its store lives under.

Trucker has no dedicated store variable: it appends ``trucker`` to
``$XDG_CACHE_HOME``, or to ``$HOME/.cache`` when that is unset. The supervisor
resolves the home once and pins it into every group, so health and the build
cannot select different stores. A relative value is refused because health runs
in a different working directory from the builds it admits.
"""

import os
import typing as typ
from pathlib import Path

from test_trucker_health import _launcher, _unavailable

from buildlimits.cache_paths import xdg_cache_home
from buildlimits.trucker import Trucker

if typ.TYPE_CHECKING:
    import pytest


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
