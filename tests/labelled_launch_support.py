"""Drive one request-labelled launch through the outcome shell to its ending."""

import typing as typ

from outcome_shell_test_support import admitted_launch

from buildlimits.outcome_record_format import OutcomeRecord
from buildlimits.supervisor_outcome_setup import GroupEnding

if typ.TYPE_CHECKING:
    from buildlimits.outcome_request_label import AnyEvidence
    from buildlimits.supervisor_outcomes import OutcomeShell

type Entry = typ.Any


def launch_and_end(
    world: typ.Any,  # ruff: ignore[any-type] - the shell's test world.
    entry: Entry,
    evidence: AnyEvidence,
) -> OutcomeShell:
    """Launch ``entry`` as request-labelled and end it with ``evidence``.

    The store salt arrives on the first tick and a row needs its key, so the
    tick comes before the launch.

    Returns
    -------
    OutcomeShell
        The shell, so the caller can close it and read what it wrote.
    """
    shell = typ.cast("OutcomeShell", world.shell)
    shell.on_tick(0.0)
    entry.is_request_labelled = True
    launch = admitted_launch(world.admission, 1)
    entry.group_id = launch.group_id
    shell.launched(entry, launch.group_id)
    shell.emptied(
        GroupEnding(launch.group_id, is_cached=True, is_clean=True, evidence=evidence)
    )
    return shell


def closed_rows(
    world: typ.Any,  # ruff: ignore[any-type] - the shell's test world.
    shell: OutcomeShell,
) -> list[OutcomeRecord]:
    """Close the shell and return the outcome rows it handed to the writer.

    Returns
    -------
    list[OutcomeRecord]
        Every outcome row written, in order.
    """
    shell.close(timeout=0.1)
    return [r for r in world.writer.records if isinstance(r, OutcomeRecord)]
