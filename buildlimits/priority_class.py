"""Classify a compile request as gating or ordinary from its own flags.

Cargo cannot schedule any dependent of a proc-macro or a build script until
that unit finishes, so a request that waits in the queue as long as any other
compile delays the whole dependency chain behind it. This adapter translates the
supplied arguments, environment and working directory into facts for
:mod:`buildlimits.priority_policy`.

The grammar is closed and fails closed. A shape this module does not name,
an argument file whose flags it cannot see, a flag missing its value and any
repeated singleton flag are all ordinary: a wrong "ordinary" costs one
request its priority, whereas a wrong "gating" lets an unrelated request skip
ahead (bounded by the admission core's bypass limit, see
:mod:`buildlimits.admission_selection`).

The classification is an observation of the request. Whether it changes the
order of admission is decided elsewhere, behind a configuration switch, so
recording the class never influences the queue.

Notes
-----
Two units the issue names cannot be classified here. A build script *being
run* is executed by Cargo directly and never reaches the rustc wrapper, and a
library that is only a build dependency is compiled with the flags of any other
library. See ADR 017.
"""

import dataclasses as dc
import posixpath
import typing as typ

from buildlimits import rustc_options
from buildlimits.priority_policy import CompileFacts, PriorityClass, decide

if typ.TYPE_CHECKING:
    import collections.abc as cabc

__all__ = ["PriorityClass", "classify"]

_PROC_MACRO = "proc-macro"
_BUILD_SCRIPT_PREFIX = "build_script_"
_STDIN = "-"
_ARGUMENT_FILE_PREFIX = "@"
_OUTPUT_FILE = "-o"
_SINGLETON_FLAGS = ("--crate-name", "--out-dir", _OUTPUT_FILE)
_VALUE_FLAGS = (*_SINGLETON_FLAGS, "--crate-type", "--emit")


@dc.dataclass(slots=True)
class _Flags:
    """The few rustc flags the classifier reads, collected in order."""

    values: dict[str, list[str]] = dc.field(
        default_factory=lambda: {flag: [] for flag in _VALUE_FLAGS}
    )
    inputs: list[str] = dc.field(default_factory=list)

    def record_argument(self, arg: str, args: cabc.Iterator[str]) -> bool:
        """Record one argument, consuming a separate operand when required.

        Returns
        -------
        bool
            Whether the argument is understood. For example, ``-L -`` uses
            the dash as its operand and leaves the input list untouched.
        """
        flag, attached = _option_parts(arg)
        if flag in rustc_options.VALUE_OPTIONS:
            operand = attached if attached is not None else next(args, None)
            if not operand:
                return False
            if flag in self.values:
                self.values[flag].append(operand)
            return True
        if arg == _STDIN or not arg.startswith("-"):
            self.inputs.append(arg)
            return True
        return arg in {"-g", "-O", "-v", "--verbose", "--test"}


def classify(
    argv: cabc.Sequence[str], env: cabc.Mapping[str, str], cwd: str
) -> PriorityClass:
    """Classify a compile request.

    Parameters
    ----------
    argv : Sequence[str]
        The requested compiler argument vector, executable first.
    env : Mapping[str, str]
        The requester's environment; only ``OUT_DIR`` is read.
    cwd : str
        The requester's working directory, against which a relative
        ``--out-dir`` is resolved.

    Returns
    -------
    PriorityClass
        ``GATING`` for a proc-macro compile, a build-script compile or a
        build-script probe; ``ORDINARY`` for everything else, including every
        request the grammar cannot read.

    Examples
    --------
    >>> classify(("rustc", "--crate-type", "proc-macro", "lib.rs"), {}, "/w").value
    'gating'
    >>> classify(("rustc", "--crate-type=lib", "lib.rs"), {}, "/w").value
    'ordinary'
    """
    flags = _read_flags(argv)
    if flags is None:
        return decide(CompileFacts())
    names = flags.values["--crate-name"]
    kinds = {
        kind for value in flags.values["--crate-type"] for kind in value.split(",")
    }
    return decide(
        CompileFacts(
            is_proc_macro=_PROC_MACRO in kinds,
            has_build_script_name=len(names) == 1
            and names[0].startswith(_BUILD_SCRIPT_PREFIX),
            is_binary=kinds == {"bin"},
            reads_stdin_only=flags.inputs == [_STDIN],
            has_confined_outputs=_confined_outputs(flags, env.get("OUT_DIR", ""), cwd),
        )
    )


def _read_flags(argv: cabc.Sequence[str]) -> _Flags | None:
    """Collect the flags the rules read, or ``None`` when they cannot be read.

    Returns
    -------
    _Flags | None
        The collected flags, or ``None`` for an argument file or a value flag
        with no value, or a repeated singleton.
    """
    # rustc expands response files before it pairs options with operands.
    if any(arg.startswith(_ARGUMENT_FILE_PREFIX) for arg in argv[1:]):
        return None
    flags = _Flags()
    args = iter(argv[1:])
    for arg in args:
        if not flags.record_argument(arg, args):
            return None
    # Ambiguity invalidates the whole request, even a marked proc-macro.
    if any(len(flags.values[flag]) > 1 for flag in _SINGLETON_FLAGS):
        return None
    return flags


def _option_parts(arg: str) -> tuple[str, str | None]:
    """Separate an attached rustc operand without splitting its contents.

    Returns
    -------
    tuple[str, str or None]
        For example, ``-L-`` yields ``("-L", "-")`` and a bare ``-L``
        leaves the next token for the caller to consume.
    """
    if arg[:2] in rustc_options.VALUE_OPTIONS and arg[2:]:
        return arg[:2], arg[2:]
    flag, separator, value = arg.partition("=")
    return flag, value if separator else None


def _confined_outputs(flags: _Flags, out_dir: str, cwd: str) -> bool:
    """Check all declared output destinations lexically.

    Returns
    -------
    bool
        Whether a build directory is known and every stated output stays
        there or goes to stdout. For example, ``-o -`` writes to stdout.
    """
    destinations = _probe_destinations(flags)
    if not out_dir or not destinations:
        return False
    base = _absolute(out_dir, cwd)
    return all(
        path == _STDIN or _is_under(_absolute(path, cwd), base) for path in destinations
    )


def _probe_destinations(flags: _Flags) -> list[str]:
    """Collect probe outputs, rejecting ambiguous defaults.

    Returns
    -------
    list[str]
        All destinations, or an empty list for an unreadable shape. For
        example, ``--emit=metadata,link=-`` needs a default for metadata.
    """
    directories = flags.values["--out-dir"]
    files = flags.values[_OUTPUT_FILE]
    if _STDIN in directories:
        return []
    defaults = directories + files
    paths = _emission_paths(flags.values["--emit"], has_default=bool(defaults))
    destinations = defaults + paths
    return destinations if all(destinations) else []


def _emission_paths(emissions: list[str], *, has_default: bool) -> list[str]:
    """Read each emission independently, preserving equals signs in paths.

    Returns
    -------
    list[str]
        Explicit paths such as ``a=b`` in ``metadata=a=b``. An empty path
        marks a missing destination when no default is available.
    """
    paths = []
    for value in emissions:
        for item in value.split(","):
            _, separator, path = item.partition("=")
            if separator or not has_default:
                paths.append(path)
    return paths


def _is_under(path: str, base: str) -> bool:
    """Report whether a normalized path is the base or lies beneath it.

    Returns
    -------
    bool
        Whether ``path`` equals ``base`` or has it as a directory prefix.
    """
    return path == base or path.startswith(base.rstrip("/") + "/")


def _absolute(path: str, cwd: str) -> str:
    """Resolve a path lexically, touching no filesystem.

    Returns
    -------
    str
        The normalized absolute path.
    """
    return posixpath.normpath(posixpath.join(cwd, path))
