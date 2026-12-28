"""Exercise legacy limit inheritance through a real isolated supervisor.

A raw compile frame emulates a client that predates full limit capture. The
child records its effective limits, and the unit journal exposes the omission.
"""

import contextlib
import dataclasses as dc
import socket
import sys

import pytest
from harness_processes import journal_records, manager_nofile_limit
from systemd_harness import Harness, systemd_user_marks, wait_for

from buildlimits import attributes, protocol

pytestmark = [
    *systemd_user_marks("needs an isolated systemd user supervisor"),
    pytest.mark.timeout(90),
]

_PROBE = """import resource
from pathlib import Path
soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
core, core_hard = resource.getrlimit(resource.RLIMIT_CORE)
Path("limits").write_text(f"{soft}:{hard}:{core}:{core_hard}")
"""


def _submit_partial_request(harness: Harness) -> None:
    """Bypass modern capture and await the legacy client's terminal reply."""
    caller = attributes.capture()
    limits = dict(caller.rlimits)
    del limits["RLIMIT_NOFILE"]
    limits["RLIMIT_CORE"] = (0, 0)
    request = protocol.CompileRequest(
        argv=(sys.executable, "-c", _PROBE),
        cwd=str(harness.work),
        env=harness.env,
        attributes=dc.replace(caller, rlimits=limits),
        fd_targets=(),
        label="legacy-limits",
        cacheable=False,
    )
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(30)
        connection.connect(harness.env["BUILD_LIMITS_SOCKET"])
        protocol.send_frame(connection, protocol.encode_request(request))
        while True:
            frame = protocol.recv_frame(connection, max_fds=0)
            assert frame is not None, "the supervisor must deliver a terminal reply"
            reply = protocol.decode_reply(frame[0])
            if isinstance(reply, protocol.Queued | protocol.Admitted):
                continue
            assert isinstance(reply, protocol.Finished), f"unexpected reply {reply!r}"
            assert reply.exit.code == 0, "the probe must complete successfully"
            return


def test_partial_request_inherits_supervisor_limit_and_warns() -> None:
    """Omitted limits inherit the unit setting while supplied limits still apply."""
    hard = manager_nofile_limit()
    with contextlib.closing(Harness(1, nofile=(257, hard))) as harness:
        harness.start()
        _submit_partial_request(harness)
        assert (harness.work / "limits").read_text() == f"257:{hard}:0:0", (
            "the child inherits the supervisor's NOFILE and applies the supplied CORE"
        )
        expected = "caller attributes incomplete: 1 resource limit(s): RLIMIT_NOFILE"
        assert wait_for(
            lambda: any(
                expected in record["MESSAGE"] and record["PRIORITY"] == "4"
                for record in journal_records(harness.unit, priority="warning")
            )
        ), harness.journal()
