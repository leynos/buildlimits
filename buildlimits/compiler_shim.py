"""Generate the per-compiler shell shim that sccache runs as the compiler.

sccache decides, per request, whether a compiler runs: it calls the configured
compiler for two hashing probes on every request and for a real compile only on
a miss or a failed extraction. A shim in place of the compiler therefore reports
exactly what sccache did (ADR 014). The shim is a POSIX ``sh`` script, one per
concrete compiler, because sccache caches a compiler by path and one path
serving two toolchains serves one toolchain's artefacts to the other.

The shim never changes the compile: it appends one line to the request's marker
file, removes the marker variable from the environment, and ``exec``s the real
compiler with its arguments, descriptors and streams untouched.
"""

import contextlib
import hashlib
import os
import shlex
import tempfile
import typing as typ
from pathlib import Path

if typ.TYPE_CHECKING:
    import collections.abc as cabc

SHIM_FORMAT = 2
"""Bump when the script changes, so a changed shim gets a new path."""

MARKER_VARIABLE = "BUILD_LIMITS_REQUEST_MARKER"
"""The marker path's variable; not ``CARGO_*``, so sccache never hashes it."""

OOM_VARIABLE = "BUILD_LIMITS_OOM_SCORE_ADJ"
"""The score a real compile is raised to; outside ``CARGO_*`` for the same reason."""

OOM_REPORT_VARIABLE = "BUILD_LIMITS_OOM_REPORT"
"""A file the shim creates, once, when it could not raise the score (ADR 016)."""

_DIGEST_LENGTH = 16
_MODE = 0o755


class ShimError(Exception):
    """A shim could not be created or trusted."""


def is_compile_call(arguments: cabc.Sequence[str]) -> bool:
    """Say whether a compiler call is the real compile.

    sccache's hashing probes pass ``--print file-names`` or ``--emit dep-info
    -o <file>`` without ``--out-dir``; the compile has ``--out-dir`` and no
    ``--print``. The generated script applies the same rule.

    Parameters
    ----------
    arguments : Sequence[str]
        The compiler's arguments, without its own name.

    Returns
    -------
    bool
        ``True`` for the real compile.

    Examples
    --------
    >>> is_compile_call(["--crate-name", "x", "--out-dir", "o"])
    True
    >>> is_compile_call(["--out-dir", "o", "--print", "file-names"])
    False
    >>> is_compile_call(["--emit", "dep-info", "-o", "t/deps.d"])
    False
    """
    has_out_dir = any(
        item == "--out-dir" or item.startswith("--out-dir=") for item in arguments
    )
    has_print = any(
        item == "--print" or item.startswith("--print=") for item in arguments
    )
    return has_out_dir and not has_print


def is_rustup_proxy(path: str | Path) -> bool:
    """Say whether ``path`` is a rustup proxy rather than a concrete compiler.

    A proxy is a link to ``rustup`` or a hard link to the ``rustup`` beside it.
    sccache resolves a proxy to the toolchain it stands for and never calls it
    again, so a shim over one would be bypassed.

    Parameters
    ----------
    path : str | Path
        The candidate compiler.

    Returns
    -------
    bool
        ``True`` when the compiler is a rustup proxy.
    """
    candidate = Path(path)
    if candidate.resolve().name == "rustup":
        return True
    sibling = candidate.parent / "rustup"
    with contextlib.suppress(OSError):
        return sibling.is_file() and candidate.samefile(sibling)
    return False


def shim_script(compiler: str) -> str:
    """Return the shim's text for one concrete compiler.

    Parameters
    ----------
    compiler : str
        The absolute path of the real compiler.

    Returns
    -------
    str
        A POSIX ``sh`` script.
    """
    return f"""#!/bin/sh
# build-limits compiler shim, format {SHIM_FORMAT}. Generated; never edited in place.
# Ranks a real compile for the OOM killer, marks the call in the request's
# marker, then becomes the real compiler. Every step fails open.
real={shlex.quote(compiler)}
marker=${{{MARKER_VARIABLE}:-}}
oom=${{{OOM_VARIABLE}:-}}
report=${{{OOM_REPORT_VARIABLE}:-}}
unset {MARKER_VARIABLE} {OOM_VARIABLE} {OOM_REPORT_VARIABLE}
out=0
print=0
for argument in "$@"; do
  case $argument in
    --out-dir|--out-dir=*) out=1 ;;
    --print|--print=*) print=1 ;;
  esac
done
if [ "$out" = 1 ] && [ "$print" = 0 ]; then
  if [ -n "$oom" ]; then
    # A compile the server runs inherits the server's score, so raise it here.
    # A score is only ever raised: lowering needs privilege.
    cur=
    {{ read -r cur < /proc/self/oom_score_adj; }} 2>/dev/null || :
    case $cur in ''|*[!0-9-]*|*?-*|-) cur=-1001 ;; esac
    case $oom in *[!0-9]*) oom= ;; esac
    if [ -n "$oom" ] && [ "$cur" -lt "$oom" ]; then
      {{ printf '%s\\n' "$oom" > /proc/self/oom_score_adj; }} 2>/dev/null ||
        {{ [ -e "$report" ] || printf 'unrankable\\n' > "$report"; }} 2>/dev/null || :
    fi
  fi
  if [ -n "$marker" ]; then
    cgroup=unknown
    {{ read -r cgroup < /proc/self/cgroup; }} 2>/dev/null || :
    {{ printf 'compile %s\\n' "$cgroup" >> "$marker"; }} 2>/dev/null || :
  fi
elif [ -n "$marker" ]; then
  {{ printf 'probe\\n' >> "$marker"; }} 2>/dev/null || :
fi
exec "$real" "$@"
"""


def shim_path(root: Path, compiler: str) -> Path:
    """Return the path of the shim for one concrete compiler.

    The digest covers the shim format and the compiler's resolved path, so two
    toolchains never share a path and a changed script never rewrites a live
    one.

    Parameters
    ----------
    root : Path
        The shim root directory.
    compiler : str
        The concrete compiler's absolute path.

    Returns
    -------
    Path
        ``<root>/<digest>/<basename>``.
    """
    seed = f"{SHIM_FORMAT}\0{compiler}".encode()
    digest = hashlib.sha256(seed).hexdigest()[:_DIGEST_LENGTH]
    return root / digest / Path(compiler).name


def install_shim(root: Path, compiler: str) -> Path:
    """Create the shim for ``compiler`` if absent and return its path.

    The file is staged beside its destination and linked into place without
    replacing anything, so a concurrent install is harmless and a live shim is
    never rewritten. An existing file is reused only when its bytes are exactly
    the expected script.

    Parameters
    ----------
    root : Path
        The shim root directory, created owner-only if missing.
    compiler : str
        The concrete compiler's absolute path.

    Returns
    -------
    Path
        The installed shim.

    Raises
    ------
    ShimError
        If the compiler is not an absolute concrete executable, is a rustup
        proxy, or the shim cannot be created or trusted.
    """
    _require_concrete(compiler)
    path = shim_path(root, compiler)
    script = shim_script(compiler)
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not path.exists():
            _link_into_place(path, script)
    except OSError as error:
        message = f"cannot install the compiler shim: {error}"
        raise ShimError(message) from error
    _require_expected(path, script)
    return path


def _require_concrete(compiler: str) -> None:
    """Refuse anything but an absolute, executable, non-proxy compiler.

    Raises
    ------
    ShimError
        If the compiler cannot safely be wrapped.
    """
    path = Path(compiler)
    if not path.is_absolute() or not path.name:
        message = "the compiler must be an absolute path"
        raise ShimError(message)
    if not (path.is_file() and os.access(path, os.X_OK)):
        message = "the compiler is not an executable file"
        raise ShimError(message)
    if is_rustup_proxy(path):
        message = "a rustup proxy cannot be wrapped: sccache bypasses it"
        raise ShimError(message)


def _link_into_place(path: Path, script: str) -> None:
    """Stage ``script`` and link it to ``path`` without replacing a file."""
    descriptor, staged = tempfile.mkstemp(dir=path.parent, prefix=".shim-")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(script)
        Path(staged).chmod(_MODE)
        with contextlib.suppress(FileExistsError):
            os.link(staged, path)
    finally:
        with contextlib.suppress(OSError):
            Path(staged).unlink()


def _require_expected(path: Path, script: str) -> None:
    """Refuse a shim whose bytes or mode are not exactly the expected script.

    Raises
    ------
    ShimError
        If the file differs from the script this release generates.
    """
    try:
        found = path.read_text(encoding="utf-8")
        executable = os.access(path, os.X_OK)
    except (OSError, UnicodeDecodeError) as error:
        message = f"cannot read the compiler shim: {error}"
        raise ShimError(message) from error
    if found != script or not executable:
        message = "an existing compiler shim does not match the expected script"
        raise ShimError(message)
