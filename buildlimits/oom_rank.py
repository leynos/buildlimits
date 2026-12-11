"""Rank an admitted compile above the control plane for the OOM killer.

The supervisor and the managed cache server run at the user manager's
``oom_score_adj`` floor, so the kernel treats them as no better a victim than
a compile unless the compile is raised above them. Neither a transient scope
nor a slice can carry ``OOMScoreAdjust``, so systemd cannot do this; and a
compile inherits its launcher's score, which is the floor.

Any process may *raise* another same-user process's score without privilege;
only lowering needs ``CAP_SYS_RESOURCE``. The supervisor therefore writes the
score for each launch child while the child waits at its barrier, before the
compiler is released. The compiler, and every process it forks, inherits it
through ``fork`` and ``exec``. See ADR 016 for the decision and for the one
case this cannot reach, a cache server's own miss compile.

Examples
--------
>>> DEFAULT_SCORE
800
>>> MIN_SCORE, MAX_SCORE
(0, 1000)
"""

import contextlib
import dataclasses as dc
import errno
import os
import typing as typ
from pathlib import Path

from buildlimits.journal import Journal

if typ.TYPE_CHECKING:
    import collections.abc as cabc

DEFAULT_SCORE = 800
# The kernel's range is -1000 to 1000, but a negative score needs privilege and
# would rank the compile *below* the control plane, so it is never valid here.
MIN_SCORE = 0
MAX_SCORE = 1000
# Replaced by tests, so no in-process test can raise a real process's score.
PROC_ROOT = Path("/proc")


def raise_score(pid: int, target: int, *, proc_root: Path | None = None) -> None:
    """Raise a process's ``oom_score_adj`` to at least ``target``.

    A score already at or above ``target`` is left alone, because lowering it
    would need privilege and would make the process a worse victim than the
    operator's own policy asked for.

    Parameters
    ----------
    pid : int
        The process to rank; it must be a same-user process.
    target : int
        The minimum score the process must end with.
    proc_root : Path | None
        The ``/proc`` to write through; the module's ``PROC_ROOT`` by default.

    Raises
    ------
    OSError
        If the score cannot be read or written.

    Examples
    --------
    >>> import tempfile
    >>> with tempfile.TemporaryDirectory() as root:
    ...     path = Path(root) / "7" / "oom_score_adj"
    ...     path.parent.mkdir()
    ...     _ = path.write_text("100")
    ...     raise_score(7, 800, proc_root=Path(root))
    ...     path.read_text().strip()
    '800'
    """
    path = (proc_root or PROC_ROOT) / str(pid) / "oom_score_adj"
    try:
        current = int(path.read_text(encoding="ascii"))
    except ValueError as error:
        msg = f"unreadable score in {path}"
        raise OSError(errno.EINVAL, msg) from error
    if current >= target:
        return
    descriptor = os.open(path, os.O_WRONLY)
    try:
        os.write(descriptor, f"{target}\n".encode("ascii"))
    finally:
        with contextlib.suppress(OSError):
            os.close(descriptor)


@dc.dataclass(slots=True)
class OomRanker:
    """Raise launch children's scores and report a failure once.

    A host that refuses the write refuses it for every compile, so a line per
    compile would drown the journal on a busy builder. The first failure names
    its cause; later ones are counted in :attr:`failures` for tests and
    diagnosis but not repeated.

    Attributes
    ----------
    log : Callable[[str], None]
        Receives the one journal line.
    failures : int
        How many rankings have failed since the supervisor started.
    """

    # ``Journal.write`` discards an unwritable stream: a closed journal must
    # cost the build only the line, never its placement.
    log: cabc.Callable[[str], None] = Journal().write
    failures: int = 0

    def rank(self, pid: int, target: int, *, group_id: str) -> bool:
        """Raise a held launch child's score, never failing the launch.

        Parameters
        ----------
        pid : int
            The held launch child.
        target : int
            The score the compile should run at.
        group_id : str
            The admission group, for the journal line.

        Returns
        -------
        bool
            Whether the child now ranks at or above ``target``.
        """
        try:
            raise_score(pid, target)
        except OSError as error:
            self.failures += 1
            if self.failures == 1:
                reason = ascii(error.strerror or type(error).__name__)[1:-1]
                self.log(
                    f"group {group_id}: cannot raise oom_score_adj to {target}: "
                    f"{reason}; compiles keep their inherited score "
                    "(not logged again)"
                )
            return False
        return True
