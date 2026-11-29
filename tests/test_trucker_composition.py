"""What a Trucker-mode group actually runs, over the shapes Cargo can ask for.

Composition happens in one place -- :meth:`buildlimits.groups.Groups.launch_spec`
-- so this module asks that one question of every caller shape that has bitten
before: a plain compiler, a Clippy or Dylint workspace wrapper Cargo installed
ahead of it, and a caller that had already wrapped the compiler in a cache of
its own.

A Trucker group is not given a size or a scheduler: ``TRUCKER_CACHE_SIZE`` is
the supported upstream setting and is forwarded from the caller unchanged. The
group is given the cache home health resolved, because Trucker derives its
store from ``XDG_CACHE_HOME`` and has no dedicated store variable. Every other
backend's operational variables are dropped, so a group cannot be pointed at a
kache or sccache instance this supervisor never accounted for.
"""

import selectors
import typing as typ
from pathlib import Path

import pytest
from cache_composition_helpers import assert_composed, composition_mark
from request_helpers import launch_pending

from buildlimits import cache_backends, compiler_argv
from buildlimits.config import SupervisorConfig
from buildlimits.groups import Groups
from buildlimits.trucker import Trucker

if typ.TYPE_CHECKING:
    from buildlimits.cache_backend import CacheBackend
    from buildlimits.systemd import UserManager

#: The configured client, distinct from every caller-supplied layer below so a
#: row cannot pass by accidentally leaving the caller's own client in place.
MANAGED = "/managed/trucker"

CACHE_HOME = Path("/var/cache/user")

#: A caller's environment, carrying one setting each backend must drop, the
#: Trucker setting it must preserve, and the caller's own cache home, which
#: composition replaces with the one health checks.
CALLER_ENV: typ.Final[dict[str, str]] = {
    "PATH": "/toolchain/bin",
    "SCCACHE_SERVER_UDS": "/run/user/1/buildlimits/sccache.sock",
    "KACHE_SOCKET_PATH": "/run/user/1/buildlimits/kache.sock",
    "TRUCKER_CACHE_SIZE": "200G",
    "XDG_CACHE_HOME": "/caller/cache",
}

CASES = composition_mark(MANAGED)


def _trucker_groups(selector: selectors.BaseSelector) -> Groups:
    """Build the registry a Trucker-mode supervisor composes its groups with."""
    settings = SupervisorConfig(
        cache_mode="trucker",
        trucker_executable=MANAGED,
        trucker_cache_home=CACHE_HOME,
    )
    backend: CacheBackend = Trucker(settings.trucker_executable, CACHE_HOME)
    return Groups(
        settings,
        typ.cast("UserManager", object()),
        selector,
        lambda: 0.0,
        backend,
    )


@CASES
def test_trucker_composition(
    selector: selectors.BaseSelector,
    requested: tuple[str, ...],
    expected: tuple[str, ...],
) -> None:
    """Every caller shape is composed with exactly one leading Trucker client."""
    assert_composed(_trucker_groups(selector), requested, expected, CALLER_ENV)


def test_trucker_groups_carry_the_probed_cache_home() -> None:
    """The group writes the store health checked, not the caller's."""
    _argv, env = Trucker(MANAGED, CACHE_HOME).compose(("/t/rustc",), CALLER_ENV)

    assert env["XDG_CACHE_HOME"] == str(CACHE_HOME), (
        "the caller's cache home would fill a store health never saw"
    )
    assert env["TRUCKER_CACHE_SIZE"] == "200G", (
        "the documented size setting is preserved for Trucker to read"
    )
    assert env["PATH"] == "/toolchain/bin", "the rest of the environment is forwarded"


def test_trucker_groups_carry_no_other_cache_settings() -> None:
    """No sccache or kache variable survives into a Trucker group."""
    _argv, env = Trucker(MANAGED, CACHE_HOME).compose(("/t/rustc",), CALLER_ENV)

    assert not [key for key in env if key.startswith("SCCACHE_")], (
        "a forwarded SCCACHE_* variable would name a server nobody accounted for"
    )
    assert not [key for key in env if key.startswith("KACHE_")], (
        "a forwarded KACHE_* variable would name a daemon nobody accounted for"
    )


def test_trucker_groups_drop_internal_helper_variables() -> None:
    """A leaked helper variable must not turn the wrapper into a reader."""
    caller = {
        "TRUCKER_READ": "a-file",
        "TRUCKER_LINKER": "cc\n/w\n/s",
        "TRUCKER_CACHE_SIZE": "200G",
    }

    _argv, env = Trucker(MANAGED, CACHE_HOME).compose(("/t/rustc",), caller)

    assert "TRUCKER_READ" not in env, "a reader variable would suppress the compile"
    assert "TRUCKER_LINKER" not in env, "a linker variable would replace the compile"
    assert env["TRUCKER_CACHE_SIZE"] == "200G", "the public size setting is forwarded"


def test_target_profile_and_nightly_flags_are_forwarded_unchanged() -> None:
    """Trucker sees the compiler's own arguments exactly as Cargo built them."""
    requested = (
        "/t/rustc",
        "--crate-name",
        "fixture",
        "--target",
        "aarch64-unknown-linux-gnu",
        "-C",
        "linker=clang",
        "-Zthreads=8",
        "--emit=dep-info,metadata,link",
    )

    argv, _env = Trucker(MANAGED, CACHE_HOME).compose(requested, {})

    assert argv == (MANAGED, *requested), (
        "composition must not add, drop or reorder a compiler flag"
    )


def test_an_uncached_group_forwards_the_callers_environment(
    selector: selectors.BaseSelector,
) -> None:
    """Only a cached group is composed, so an uncached one is untouched."""
    spec = _trucker_groups(selector).launch_spec(
        launch_pending(("/t/rustc", "-vV"), CALLER_ENV), cached=False
    )

    assert spec.argv == ("/t/rustc", "-vV"), spec.argv
    assert spec.env["XDG_CACHE_HOME"] == "/caller/cache", (
        "an uncached group forwards the caller's environment verbatim"
    )


@pytest.mark.parametrize("layer", ["trucker", "kache", "sccache"])
def test_the_adapter_recognizes_the_compiler_behind_a_cache_layer(
    layer: str,
) -> None:
    """The one normalization seam removes any supported caller cache layer."""
    requested = (f"/opt/bin/{layer}", "/t/rustc", "-vV")

    assert compiler_argv.compiler_argv(requested) == ("/t/rustc", "-vV"), (
        "switching backends must not leave the other cache nested"
    )


#: One configured backend and the client it composes, for the switch check.
SWITCH_CASES: typ.Final[tuple[tuple[SupervisorConfig, str], ...]] = (
    (
        SupervisorConfig(cache_mode="trucker", trucker_executable="/managed/trucker"),
        "/managed/trucker",
    ),
    (
        SupervisorConfig(
            cache_mode="kache",
            kache_executable="/managed/kache",
            kache_socket=Path("/run/kache.sock"),
        ),
        "/managed/kache",
    ),
    (SupervisorConfig(cache_mode="sccache"), "sccache"),
)


@pytest.mark.parametrize(
    ("settings", "client"), SWITCH_CASES, ids=["trucker", "kache", "sccache"]
)
def test_a_caller_layer_is_stripped_when_switching_to_every_mode(
    selector: selectors.BaseSelector,
    settings: SupervisorConfig,
    client: str,
) -> None:
    """Every selected backend sees a bare compiler, whatever the caller wrapped.

    This is the switch the issue calls out: a caller that already wrapped rustc
    in Trucker must not produce ``kache trucker rustc`` after a mode change.
    """
    built = cache_backends.select(settings, typ.cast("UserManager", object()))
    groups = Groups(
        settings,
        typ.cast("UserManager", object()),
        selector,
        lambda: 0.0,
        built.composition,
    )
    spec = groups.launch_spec(
        launch_pending(("trucker", "/t/rustc", "-vV"), {}), cached=True
    )

    assert spec.argv[0] == client, f"{settings.cache_mode} composed {spec.argv[0]!r}"
    assert "trucker" not in spec.argv[1:], (
        f"{settings.cache_mode} kept the caller's Trucker layer: {spec.argv}"
    )


def test_a_caller_layer_is_stripped_in_direct_mode(
    selector: selectors.BaseSelector,
) -> None:
    """A direct group must not keep a cache layer either."""
    direct = Groups(
        SupervisorConfig(cache_mode="direct"),
        typ.cast("UserManager", object()),
        selector,
        lambda: 0.0,
    )
    spec = direct.launch_spec(
        launch_pending(("trucker", "/t/rustc", "-vV"), {}), cached=False
    )
    assert spec.argv == ("/t/rustc", "-vV"), "direct mode strips the cache layer too"
