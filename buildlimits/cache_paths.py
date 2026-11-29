"""Path facts the cache adapters share.

Both in-scope caches create their store on first use, so a directory that does
not exist yet is usable when its nearest existing parent is writable. The same
rule answers health for kache's configured store and for Trucker's store,
which is derived from an XDG cache home rather than named directly.

Resolving a cache home is part of this module because health and composition
must agree on the store. Trucker has no environment variable of its own for the
store: it appends ``trucker`` to ``$XDG_CACHE_HOME``, or to ``$HOME/.cache``
when that is unset. A relative value is refused rather than interpreted,
because the supervisor and an admitted group can have different working
directories and would then resolve different stores.
"""

import os
import shutil
import typing as typ
from pathlib import Path

if typ.TYPE_CHECKING:
    import collections.abc as cabc

#: The shared health-probe budget for a cache client. Both in-scope caches run
#: a bounded client probe on every admission cycle, so a client that accepts a
#: call and then stalls cannot hold the supervisor open.
STATUS_TIMEOUT_SECONDS = 0.5


def is_writable(directory: Path) -> bool:
    """Report whether a cache store can be created or written.

    A directory that does not exist yet is acceptable when its nearest existing
    parent is writable, because the supported caches create their store on
    first use.

    Parameters
    ----------
    directory : Path
        The store directory to check.

    Returns
    -------
    bool
        ``True`` when the directory exists and is writable, or can be created.

    Examples
    --------
    >>> import tempfile
    >>> with tempfile.TemporaryDirectory() as directory:
    ...     is_writable(Path(directory))
    True
    """
    probe = directory
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        return probe.is_dir() and os.access(probe, os.W_OK | os.X_OK)
    except OSError:
        return False


def resolved_client(executable: str) -> str | None:
    """Resolve a configured cache client on the supervisor's own ``PATH``.

    A successful lookup is made absolute. ``shutil.which`` preserves a relative
    ``PATH`` entry, and the composed group runs in the requesting build's
    working directory rather than the supervisor's, so a relative result could
    name a different file or none at all.

    Parameters
    ----------
    executable : str
        An absolute path or a bare name.

    Returns
    -------
    str | None
        The resolved absolute file, or ``None`` when nothing runnable matches.
    """
    found = shutil.which(executable)
    return None if found is None else str(Path(found).absolute())


def client_with_writable_store(executable: str, store: Path | None) -> str | None:
    """Resolve a client and require its store to be usable.

    Both in-scope caches answer health with the same first two questions: can
    the supervisor run the configured client, and can it write the store? Only
    the third question differs, so this helper answers the shared pair and the
    backend answers its own probe.

    Parameters
    ----------
    executable : str
        The configured client, absolute or a bare name.
    store : Path | None
        The store to check, or ``None`` when the backend resolves its own and
        health cannot name it.

    Returns
    -------
    str | None
        The resolved client when the store is usable, otherwise ``None``.
    """
    client = resolved_client(executable)
    if client is None:
        return None
    if store is not None and not is_writable(store):
        return None
    return client


def compose_client(
    executable: str,
    argv: tuple[str, ...],
    env: cabc.Mapping[str, str],
    *,
    drop_prefixes: tuple[str, ...],
) -> tuple[tuple[str, ...], dict[str, str]]:
    """Prefix a compiler invocation with a resolved cache client.

    The shared shape of every in-scope backend's composition is the same: drop
    the other caches' operational variables and write out the resolved client
    so the group runs the file health probed. The backend adds its own
    settings to the returned environment.

    Parameters
    ----------
    executable : str
        The configured client, absolute or a bare name.
    argv : tuple[str, ...]
        The bare compiler invocation.
    env : Mapping[str, str]
        The requesting build's environment.
    drop_prefixes : tuple[str, ...]
        Variable prefixes the composed group must not carry.

    Returns
    -------
    tuple[tuple[str, ...], dict[str, str]]
        The composed argument vector and environment.
    """
    composed = {
        key: value for key, value in env.items() if not key.startswith(drop_prefixes)
    }
    client = resolved_client(executable) or executable
    return (client, *argv), composed


def xdg_cache_home(configured: Path | None, env: cabc.Mapping[str, str]) -> Path | None:
    """Resolve the absolute XDG cache home a Trucker store lives under.

    Precedence is the configured value, then ``$XDG_CACHE_HOME``, then
    ``$HOME/.cache``. The result is refused when it is relative or when none of
    those names an absolute directory: Trucker itself would interpret a
    relative value from the process's working directory, and health runs in a
    different directory from the builds it admits.

    Parameters
    ----------
    configured : Path | None
        The value written as ``trucker_cache_home``, or ``None`` when the
        supervisor's own environment decides.
    env : Mapping[str, str]
        The environment to consult when nothing is configured.

    Returns
    -------
    Path | None
        The absolute cache home, or ``None`` when it cannot be resolved
        unambiguously.

    Examples
    --------
    >>> xdg_cache_home(Path("/c"), {})
    PosixPath('/c')
    >>> xdg_cache_home(None, {"XDG_CACHE_HOME": "/x"})
    PosixPath('/x')
    >>> xdg_cache_home(None, {"HOME": "/h"})
    PosixPath('/h/.cache')
    >>> xdg_cache_home(None, {"XDG_CACHE_HOME": "relative"}) is None
    True
    """
    if configured is not None:
        return configured if configured.is_absolute() else None
    value = env.get("XDG_CACHE_HOME")
    if value:
        path = Path(value)
        return path if path.is_absolute() else None
    home = env.get("HOME")
    if not home:
        return None
    path = Path(home)
    return path / ".cache" if path.is_absolute() else None
