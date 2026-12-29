"""Proxy lookup acceptance through the real systemd user manager."""

from decimal import Decimal

import pytest
import rustc_query_support
import rustup_proxy_support
import systemd_harness
import systemd_world
from pytest_bdd import given, scenarios, then, when
from pytest_bdd.parsers import parse

pytestmark = systemd_harness.systemd_user_marks(
    "proxy lookup requires an opted-in systemd user manager and busctl"
)
pytestmark.append(pytest.mark.timeout(180))

scenarios("features/proxy_lookup_on_systemd.feature")


class World(systemd_world.World):
    """One isolated supervisor and the proxy lookup its adapter observes."""


world = systemd_world.scenario_world(World)


@given(parse('a supervisor with cache outcome recording "{mode}"'))
def _start_supervisor(world: World, mode: str) -> None:
    """Start the requested outcome policy for the same proxy observations."""
    world.harness = systemd_harness.Harness(
        1,
        cached=mode == "record",
        options=systemd_harness.HarnessOptions(cache_outcomes=mode),
    )
    world.h.start()


@when("one compile uses a delayed rustup proxy")
def _compile_through_proxy(world: World) -> None:
    """Resolve a real proxy query and run its named concrete compiler."""
    toolchain = world.h.work / "toolchain"
    rustc_query_support.temporary_executable(
        toolchain / "bin" / "rustc", "#!/bin/sh\nexit 0\n"
    )
    proxy = rustup_proxy_support.make_rustup_proxy(
        world.h.work / "cargo",
        "#!/bin/sh\nsleep 0.05\nprintf '%s\\n' \"$PROXY_SYSROOT\"\n",
    )
    build = world.h.invoke(
        ("rustc", "--crate-name", "proxy_measurement", "--crate-type", "lib", "-"),
        env={
            "PATH": f"{proxy.parent}:/usr/bin",
            "PROXY_SYSROOT": str(toolchain),
        },
    )
    world.builds.append(build)
    assert build.wait(timeout=60) == 0, world.h.journal()


@then("status and journal report one proxy lookup without duplicate admission fields")
def _lookup_is_reported_once(world: World) -> None:
    """Compare status with the journal independently of outcome recording."""
    status = world.h.status()
    summary = status["proxy_lookup"]
    assert summary["count"] == 1, summary
    assert summary["total_ms"] > 0, summary
    assert summary["max_ms"] == summary["total_ms"], summary
    assert summary["failures"] == {}, summary

    [metric] = world.h.read_metric_events("proxy_lookup")
    metric_seconds = Decimal(metric["BUILD_LIMITS_PROXY_SECONDS"])
    summary_seconds = Decimal(summary["total_ms"]) / Decimal(1000)
    assert metric_seconds == summary_seconds, metric
    [admission] = world.h.read_metric_events("request_admitted")
    assert "BUILD_LIMITS_PROXY_SECONDS" not in admission, admission
