"""Readiness-specific pytest-bdd steps for cache recovery acceptance."""

import typing as typ

if typ.TYPE_CHECKING:
    from systemd_harness import Harness


class RecoveryWorld(typ.Protocol):
    """The acceptance state shared by the cache recovery scenarios."""

    harness: Harness


def admission_readiness_restored(recovery_world: RecoveryWorld) -> None:
    """Require ready status after attribution or verified operator recovery."""
    code, document = recovery_world.harness.readiness_status()
    admission = document["admission"]
    assert code == 0, "verified accounting restores the readiness exit"
    assert admission["state"] in {"ready", "saturated"}, (
        "the recovered admission has a normal state"
    )
    assert admission["ready"] is True, "the recovered host is ready"
