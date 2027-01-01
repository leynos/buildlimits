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
through ``fork`` and ``exec``. The compiler shim ranks the server's own
miss compiles and reports its first observed refusal to the same counter
(ADR 016).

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
import functools
import os
import typing as typ
from pathlib import Path

from buildlimits.journal import Journal
from buildlimits.journal_priority import Priority

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.config import SupervisorConfig

DEFAULT_SCORE = 800
# The kernel's range is -1000 to 1000, but a negative score needs privilege and
# would rank the compile *below* the control plane, so it is never valid here.
MIN_SCORE = 0
MAX_SCORE = 1000
# A constant default, never rebound: a test that must not touch a live process
# hands its own stand-in to :class:`OomRanker` instead of patching this.
DEFAULT_PROC_ROOT = Path("/proc")


def raise_score(pid: int, target: int, *, proc_root: Path = DEFAULT_PROC_ROOT) -> None:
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
    proc_root : Path
        The ``/proc`` to write through; the real one by default.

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
    path = proc_root / str(pid) / "oom_score_adj"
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


# Which refusals share a remedy: a permission problem the operator can fix, a
# process that exited before it could be ranked, and a score file the kernel
# did not format as a number. Anything else is one more bounded bucket.
_REASON_BY_ERRNO = {
    errno.EACCES: "denied",
    errno.EPERM: "denied",
    errno.ENOENT: "gone",
    errno.ESRCH: "gone",
    errno.EINVAL: "invalid",
}


def failure_reason(error: OSError) -> str:
    """Name why a ranking failed from a closed set, never from free text.

    Parameters
    ----------
    error : OSError
        The failure :func:`raise_score` raised.

    Returns
    -------
    str
        ``denied``, ``gone``, ``invalid`` or ``other``.

    Examples
    --------
    >>> failure_reason(PermissionError(errno.EACCES, "Permission denied"))
    'denied'
    >>> failure_reason(OSError("no errno"))
    'other'
    """
    return _REASON_BY_ERRNO.get(error.errno or 0, "other")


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
    proc_root : Path
        The ``/proc`` the scores are written through; a test injects a
        stand-in so no in-process placement can touch a live process.
    failure_observer : Callable[[str, int], object] | None
        Called with the bounded :func:`failure_reason` and the running count
        of failures on every failed ranking, not only the first, so a metric
        can count them and bound how many it raises to a warning.
    failures : int
        How many rankings have failed since the supervisor started.
    """

    log: cabc.Callable[[str], None]
    proc_root: Path = DEFAULT_PROC_ROOT
    failure_observer: cabc.Callable[[str, int], object] | None = None
    failures: int = 0
    _launch_warned: bool = dc.field(default=False, init=False)
    _observer_warned: bool = dc.field(default=False, init=False)

    def observe_failure(self, reason: str) -> None:
        """Count a launch refusal or an observed shim refusal.

        Parameters
        ----------
        reason : str
            A bounded refusal reason, as failure_reason() gives (such as
            ``denied``, ``gone``, ``invalid`` or ``other``). Each call adds
            one to the shared :attr:`failures` counter.
        """
        self.failures += 1
        if self.failure_observer is not None:
            try:
                self.failure_observer(reason, self.failures)
            except Exception:  # ruff: ignore[catch-exception-or-base-exception] - diagnostic faults cannot affect a compile.
                if not self._observer_warned:
                    self._observer_warned = True
                    with contextlib.suppress(OSError):
                        self.log(
                            "OOM ranking failure observer failed (not logged again)"
                        )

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
            raise_score(pid, target, proc_root=self.proc_root)
        except OSError as error:
            self.observe_failure(failure_reason(error))
            if not self._launch_warned:
                self._launch_warned = True
                reason = ascii(error.strerror or type(error).__name__)[1:-1]
                self.log(
                    f"group {group_id}: cannot raise oom_score_adj to {target}: "
                    f"{reason}; compiles keep their inherited score "
                    "(not logged again)"
                )
            return False
        return True


def warning_ranker(
    *,
    proc_root: Path = DEFAULT_PROC_ROOT,
    failure_observer: cabc.Callable[[str, int], object] | None = None,
) -> OomRanker:
    """Build a ranker that writes its one line to the journal at warning.

    ``Journal.write`` discards an unwritable stream: a closed journal must cost
    the build only the line, never its placement. The writer is made here, when
    a ranker is built, rather than once when this module is imported.

    Parameters
    ----------
    proc_root : Path
        The ``/proc`` the scores are written through.
    failure_observer : Callable[[str, int], object] | None
        Called with the bounded failure reason and the running count of
        failures on every failed ranking.

    Returns
    -------
    OomRanker
        A ranker whose refusal line is a warning.
    """
    write = functools.partial(Journal().write, priority=Priority.WARNING)
    return OomRanker(log=write, proc_root=proc_root, failure_observer=failure_observer)


def score_rules() -> tuple[tuple[cabc.Callable[[SupervisorConfig], bool], str], ...]:
    """Return the validation rules for the compiler score setting.

    Returns
    -------
    tuple[tuple[Callable[[SupervisorConfig], bool], str], ...]
        The rules and the message each reports when it fails.
    """
    return (
        (
            lambda config: MIN_SCORE <= config.compiler_oom_score_adj <= MAX_SCORE,
            f"compiler_oom_score_adj must be between {MIN_SCORE} and {MAX_SCORE}",
        ),
    )
