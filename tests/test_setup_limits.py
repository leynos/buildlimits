"""Keep read-only kernel limit inspection separate from bus activation.

The query receives a validated manager identity. Its only effect is its supplied
prlimit reader, with no runner, retry or activation dependency.
"""

import resource
from pathlib import Path

from buildlimits import setup_limits


def test_limit_query_only_reads_the_identified_process() -> None:
    """The read path needs one kernel query and no bus activation or retry."""
    calls: list[tuple[int, int]] = []

    def read(pid: int, kind: int) -> tuple[int, int]:
        """Record one supplied kernel observation.

        Returns
        -------
        tuple[int, int]
            Soft and hard limits for the existing process.
        """
        calls.append((pid, kind))
        return 1024, 65536

    assert setup_limits.manager_limits(777, ["/custom/user"], read) == (
        65536,
        [Path("/custom/user")],
    ), "preserve the validated unit search path"
    assert calls == [(777, resource.RLIMIT_NOFILE)], "issue only the kernel read"
