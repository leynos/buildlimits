"""Compose the command an admitted group runs, recording how it was labelled.

Composing a cached launch has effects: the request's shim is installed and its
marker path is reserved, and the entry learns that it will report per request.
That is why it is a named command here, called once by
:meth:`buildlimits.groups.Groups.place`, and not part of the pure
:meth:`buildlimits.groups.Groups.launch_spec` that builds the launch child's
specification from its result.
"""

import dataclasses as dc
import typing as typ

from buildlimits.compiler_argv import compiler_argv
from buildlimits.compiler_resolution import UNRESOLVED_VARIABLE

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.groups import Groups
    from buildlimits.requesters import Pending


@dc.dataclass(frozen=True, slots=True)
class LaunchCommand:
    """The command and environment a launch child will run.

    Attributes
    ----------
    argv : tuple[str, ...]
        The compiler invocation, composed with the cache backend when cached.
    env : dict[str, str]
        The compiler's environment.
    """

    argv: tuple[str, ...]
    env: dict[str, str]


def compose_launch(groups: Groups, entry: Pending, *, cached: bool) -> LaunchCommand:
    """Compose a request's command, reserving its marker and labelling its entry.

    A cached launch installs the request's shim, reserves a marker path (first
    deleting any stale file there) through the group's label source, and sets
    ``entry.is_request_labelled`` from the decision. An uncached launch does
    none of that.

    Parameters
    ----------
    groups : Groups
        The owner of the label source and the cache backend.
    entry : Pending
        The admitted request, with its group identifier set; the only change
        made to it is the labelling flag.
    cached : bool
        Whether to compose the compiler with the cache backend.

    Returns
    -------
    LaunchCommand
        What the launch child will run.

    Examples
    --------
    ``groups.launch_spec(entry, compose_launch(groups, entry, cached=True))``
    composes the command, then builds the launch child's specification from it.
    """
    request = entry.request
    argv = compiler_argv(request.argv)
    if not cached:
        return LaunchCommand(argv, _without_resolution_note(request.env))
    plan = groups.labels.compose_and_reserve(argv, request.env, entry.group_id)
    # The one place a launch records that it will report per request.
    entry.is_request_labelled = plan.is_labelled
    composed_argv, env = groups.backend.compose(
        plan.argv, _without_resolution_note(plan.env)
    )
    return LaunchCommand(composed_argv, env)


def _without_resolution_note(env: cabc.Mapping[str, str]) -> dict[str, str]:
    """Drop the adapter's note on why it named no compiler.

    The note is for the label source to count; the compiler must see exactly
    the environment it was given.

    Returns
    -------
    dict[str, str]
        A copy of ``env`` without ``BUILD_LIMITS_COMPILER_UNRESOLVED``.
    """
    return {k: v for k, v in env.items() if k != UNRESOLVED_VARIABLE}
