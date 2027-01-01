"""Compose the command an admitted group runs, saying how it was labelled.

Composing a cached launch has effects: the request's shim is installed and its
marker path is reserved. That is why it is a named command here, called once by
:meth:`buildlimits.groups.Groups.place`, and not part of the pure
:meth:`buildlimits.groups.Groups.launch_spec` that builds the launch child's
specification from its result. It takes only the label source and the cache
backend it uses, and it changes nothing it is given: the decision comes back in
:class:`LaunchCommand`, and the caller records it.
"""

import dataclasses as dc
import typing as typ

from buildlimits import launch
from buildlimits.cache_modes import is_cache
from buildlimits.compiler_argv import compiler_argv
from buildlimits.compiler_resolution import UNRESOLVED_VARIABLE

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.cache_backend import CacheBackend
    from buildlimits.request_labels import LabelSource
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
    is_labelled : bool
        Whether the request was wrapped in its shim, so that it reports its
        cache outcome per request.
    """

    argv: tuple[str, ...]
    env: dict[str, str]
    is_labelled: bool


def compose_launch(
    labels: LabelSource, backend: CacheBackend, entry: Pending, *, cached: bool
) -> LaunchCommand:
    """Compose a request's command, reserving its marker through ``labels``.

    A cached launch installs the request's shim and reserves a marker path
    (first deleting any stale file there) through the label source. An uncached
    launch does neither. ``entry`` is only read; the caller records
    :attr:`LaunchCommand.is_labelled` on it.

    Parameters
    ----------
    labels : LabelSource
        Installs the shim, prepares ranking reports and reserves the marker.
    backend : CacheBackend
        Composes the compiler with the cache.
    entry : Pending
        The admitted request, with its group identifier set.
    cached : bool
        Whether to compose the compiler with the cache backend.

    Returns
    -------
    LaunchCommand
        What the launch child will run, and whether it is labelled.

    Examples
    --------
    ``Groups.launch_spec(entry, compose_launch(labels, backend, entry, cached=True))``
    composes the command, then builds the launch child's specification from it.
    """
    request = entry.request
    argv = compiler_argv(request.argv)
    if not cached:
        env = _without_resolution_note(request.env)
        return LaunchCommand(argv, env, is_labelled=False)
    plan = labels.prepare_and_compose(argv, request.env, entry.group_id, request.cwd)
    composed_argv, env = backend.compose(plan.argv, _without_resolution_note(plan.env))
    return LaunchCommand(composed_argv, env, plan.is_labelled)


def launch_spec(entry: Pending, command: LaunchCommand) -> launch.LaunchSpec:
    """Build the launch spec from a composed command and compiler targets.

    The strict custody channel remains owned by placement.

    Returns
    -------
    launch.LaunchSpec
        Launch child configuration.
    """
    request = entry.request
    return launch.LaunchSpec(
        argv=command.argv,
        env=command.env,
        cwd=request.cwd,
        received_fds=tuple(entry.fds),
        fd_targets=request.fd_targets,
        plan=entry.plan,
    )


def cache_notice(
    cache_mode: str,
    backend: CacheBackend,
    entry: Pending,
    *,
    cached: bool,
) -> str:
    """Explain when a request that wanted caching must run directly.

    Rustdoc and configured direct mode never meant to be cached, and a cached
    group is serving the request as asked. Only the remaining case -- a request
    that wanted a cache and did not get one -- has anything to tell the build.

    Returns
    -------
    str
        A line for the build's standard error, or an empty string.
    """
    wanted = entry.request.cacheable and is_cache(cache_mode)
    if cached or not wanted:
        return ""
    return backend.fallback_notice()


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
