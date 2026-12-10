"""The diagnostic a failed fork leaves on the request is bounded and path-free."""

import typing as typ

from buildlimits import launch
from buildlimits.launch import LaunchSpec

if typ.TYPE_CHECKING:
    from buildlimits.attributes import AttributePlan


def test_a_spawn_failure_names_the_program_errno_and_descriptor_limit() -> None:
    """Only the base name of the program appears, never its directory."""
    spec = LaunchSpec(
        argv=("/secret/toolchain/bin/rustc", "-vV"),
        env={},
        cwd="/",
        received_fds=(),
        fd_targets=(),
        plan=typ.cast("AttributePlan", None),
    )

    text = launch.spawn_failure(spec, OSError(24, "Too many open files"))

    assert text.startswith("cannot start rustc: stage=spawn errno=24 nofile="), text
    assert "/secret" not in text, "the directory is never reported"
