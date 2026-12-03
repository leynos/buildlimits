"""Opt-in offline integration check for Trucker through the supervisor.

This is the end-to-end shape the issue asks for: Cargo invokes
``build-limits-rustc``, the supervisor admits each compiler group, and the
group is composed with the pinned Trucker release. The fixture is one binary
crate with no dependencies, so every build runs ``--offline``.

The sequence is the one a stale cache would fail:

- a cold build stores a miss;
- a fresh git worktree restores the crate from the store, and Trucker's own
  log records a hit;
- the first edit in the fresh worktree compiles and prints the new value;
- a divergent edit in the original worktree prints its own value, and the
  fresh worktree still prints the first edit.

A direct build of the same source states is the oracle: with the same edit it
prints the same value, so a stale reuse cannot pass as success. The
supervisor's admission metrics must name ``trucker`` throughout.

The fixture holds Trucker's collection lock. Trucker evicts entries while its
store's filesystem is below its free-space floor, so a host near full would
remove the entry this sequence expects to restore and report a cache miss the
cache never had the chance to serve.
"""

import dataclasses as dc
import os
import typing as typ
from pathlib import Path

import pytest
from harness_config import BackendSettings, TruckerSettings
from harness_units import systemd_user_marks
from systemd_harness import Harness
from trucker_cargo import (
    add_worktree,
    admission_metrics,
    build_offline,
    cargo_environment,
    fixture_outcomes,
    hold_collection,
    make_repository,
    run_fixture,
    set_value,
    settle,
    store_log,
)
from trucker_host import (
    require_supported_toolchain,
    trucker_binary,
    trucker_host_marks,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

pytestmark = [
    *trucker_host_marks(),
    *systemd_user_marks("needs a systemd user manager and busctl"),
    pytest.mark.timeout(900),
]


#: Every Cargo setting that can name a wrapper. An empty value is Cargo's
#: documented override that disables a configured wrapper.
WRAPPER_VARIABLES = (
    "RUSTC_WRAPPER",
    "RUSTC_WORKSPACE_WRAPPER",
    "CARGO_BUILD_RUSTC_WRAPPER",
    "CARGO_BUILD_RUSTC_WORKSPACE_WRAPPER",
)


def _direct_environment(env: cabc.Mapping[str, str]) -> dict[str, str]:
    """Return a Cargo environment that composes no cache wrapper.

    Returns
    -------
    dict[str, str]
        The environment with every wrapper setting overridden to empty.
    """
    direct = dict(env)
    direct.update(dict.fromkeys(WRAPPER_VARIABLES, ""))
    return direct


def _outcomes(cache_home: Path) -> list[str]:
    """Read the fixture's Trucker outcomes from the store log.

    Returns
    -------
    list[str]
        One outcome per fixture invocation, in order.
    """
    return fixture_outcomes(store_log(cache_home))


@dc.dataclass(frozen=True, slots=True)
class _Fixture:
    """The repository, worktrees, toolchain and environment one check drives."""

    repository: Path
    fresh: Path
    cargo: str
    env: cabc.Mapping[str, str]
    cache_home: Path


def _cold_and_restored(fixture: _Fixture) -> None:
    """Require a stored cold miss and a fresh-worktree hit."""
    repository, fresh, cargo, env = (
        fixture.repository,
        fixture.fresh,
        fixture.cargo,
        fixture.env,
    )
    cache_home = fixture.cache_home
    settle()
    build_offline(cargo, repository, env)
    assert run_fixture(repository, env) == "1", "the cold build prints its value"
    assert _outcomes(cache_home)[-1] == "miss", (
        f"the cold build must be a stored miss: {_outcomes(cache_home)}"
    )

    add_worktree(repository, fresh)
    build_offline(cargo, fresh, env)
    assert run_fixture(fresh, env) == "1", "the restored crate prints its value"
    assert "hit" in _outcomes(cache_home), (
        f"the fresh worktree must restore the crate: {_outcomes(cache_home)}"
    )


def _edited_worktrees(fixture: _Fixture) -> None:
    """Require the first and divergent edits to compile separately."""
    repository, fresh, cargo, env = (
        fixture.repository,
        fixture.fresh,
        fixture.cargo,
        fixture.env,
    )
    cache_home = fixture.cache_home
    set_value(fresh, "2")
    settle()
    before_first = len(_outcomes(cache_home))
    build_offline(cargo, fresh, env)
    assert run_fixture(fresh, env) == "2", "the first edit must be compiled"
    first_outcomes = _outcomes(cache_home)
    assert len(first_outcomes) > before_first, "the first edit wrote an outcome"
    assert first_outcomes[-1].startswith("miss"), (
        f"the first edit must not reuse the old entry: {first_outcomes}"
    )

    set_value(repository, "3")
    settle()
    before_divergent = len(_outcomes(cache_home))
    build_offline(cargo, repository, env)
    assert run_fixture(repository, env) == "3", "the divergent edit compiles"
    divergent_outcomes = _outcomes(cache_home)
    assert len(divergent_outcomes) > before_divergent, (
        "the divergent edit wrote a new outcome"
    )
    assert divergent_outcomes[-1].startswith("miss"), (
        f"the divergent edit must not reuse the other entry: {divergent_outcomes}"
    )

    # Rewriting the same source makes Cargo run the compiler again while the
    # content, and therefore Trucker's key, is unchanged. Trucker may compile an
    # own-crate rebuild from a session candidate rather than report a hit, but
    # the store must still be the path, never a passthrough.
    set_value(fresh, "2")
    settle()
    before_rebuild = len(_outcomes(cache_home))
    build_offline(cargo, fresh, env)
    assert run_fixture(fresh, env) == "2", (
        "the untouched fresh worktree keeps its own first edit"
    )
    rebuild_outcomes = _outcomes(cache_home)
    assert len(rebuild_outcomes) > before_rebuild, (
        "touching the source must make Cargo invoke the compiler again"
    )
    assert rebuild_outcomes[-1].startswith(("hit", "miss")), (
        f"the rebuild must be served by the cache, not passed through: {rebuild_outcomes}"
    )


def _direct_oracle(
    repository: Path,
    direct: Path,
    cargo: str,
    env: cabc.Mapping[str, str],
) -> None:
    """Require a direct build of the same source states to agree."""
    direct_env = _direct_environment(env)
    add_worktree(repository, direct)
    settle()
    build_offline(cargo, direct, direct_env)
    assert run_fixture(direct, direct_env) == "1", (
        "the direct build is the oracle for the unedited source"
    )
    set_value(direct, "2")
    settle()
    build_offline(cargo, direct, direct_env)
    assert run_fixture(direct, direct_env) == "2", (
        "the direct build agrees with the cached first edit"
    )


def _assert_admitted(harness: Harness) -> None:
    """Require every Cargo compile to have been admitted through Trucker."""
    admitted = admission_metrics(harness)
    assert admitted, "Cargo's compiles must have passed through admission"
    assert all(
        record.get("BUILD_LIMITS_CACHE_BACKEND") == "trucker" for record in admitted
    ), admitted
    assert all(
        record.get("BUILD_LIMITS_CACHE_PATH") == "cached" for record in admitted
    ), admitted


def test_real_trucker_restores_a_fresh_worktree_and_keeps_edits_distinct(
    tmp_path: Path,
) -> None:
    """A warm store serves a fresh worktree without hiding later edits."""
    rustc, cargo = require_supported_toolchain()
    trucker = trucker_binary()
    repository = make_repository(tmp_path)
    fresh = tmp_path / "fresh"
    direct = tmp_path / "direct"
    cache_home = tmp_path / "cache"
    cache_home.mkdir()
    harness = Harness(
        1,
        backend=BackendSettings(
            trucker=TruckerSettings(
                enabled=True, executable=trucker, cache_home=cache_home
            )
        ),
    )
    try:
        harness.start()
        assert harness.status()["caching"] is True, "the real client is healthy"
        cargo_home = tmp_path / "cargo-home"
        cargo_home.mkdir()
        env = cargo_environment(harness, rustc, cargo, cargo_home)

        fixture = _Fixture(repository, fresh, cargo, env, cache_home)
        with hold_collection(cache_home):
            _cold_and_restored(fixture)
            _edited_worktrees(fixture)
            _direct_oracle(repository, direct, cargo, env)
            _assert_admitted(harness)
    finally:
        harness.close()


def test_the_direct_environment_reaches_cargo_without_a_wrapper() -> None:
    """The oracle build really is direct rather than silently wrapped."""
    env = {"RUSTC_WRAPPER": "/wrapper", "PATH": os.environ.get("PATH", "")}

    direct = _direct_environment(env)

    assert all(not direct[key] for key in WRAPPER_VARIABLES), (
        "the oracle must override every wrapper setting"
    )
    assert direct["PATH"] == env["PATH"], "the rest of the environment is unchanged"
