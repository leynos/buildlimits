"""Compiler flags that may accompany Cargo's target-information probe.

Cargo appends the user's ``RUSTFLAGS`` to the probe (``target_info.rs`` at
`fe2f314aef06e688a9517da1ac0577bb1854d01f`, ``process.args(&rustflags)``). The
flag families below are accepted only because rustc at commit
`a293cc4af8b26701c42738381c0c6f9d2ba881e0` leaves ``run_compiler``
(``compiler/rustc_driver_impl/src/lib.rs``) through ``print_crate_info``'s
``Compilation::Stop`` before it parses the crate, expands macros, lints or
links, once the probe's ``--print`` kinds are present. None of these flags
changes that exit:

- Lint levels (``-A``/``-D``/``-F``/``-W`` and ``--cap-lints``) only seed the
  lint store, which the probe never runs.
- ``-C link-arg`` and ``-C linker`` are read only by the link step, which an
  information query never reaches. ``--print=link-args`` and
  ``--print=native-static-libs``, the prints that do depend on linking, stay
  outside the print allow-list.
- ``-Z threads`` sizes the query thread pool.
- ``--cfg`` adds a name or name-value pair to the cfg set. The probe's
  ``--print=cfg`` echoes it.
- ``--verbose`` and ``--diagnostic-width`` change diagnostic rendering only.

The Clippy driver (``src/tools/clippy/src/driver.rs`` at the same commit)
treats any ``--print`` as an information query and hands the unchanged
arguments to ``rustc_driver``. Dylint's driver (``driver/src/lib.rs`` at
`9adfa398661273ca7dc99df9bf2c26ae6f61b1c5`) forwards its arguments to
``rustc_driver`` unchanged apart from its own ``-V`` check. Neither driver
gives these flags a different meaning.

Every other token, including all other ``-C`` and ``-Z`` options, ``--emit``
and output paths, is left to the caller's fail-closed handling.
"""

import dataclasses
import re

# The levels rustc accepts for ``--cap-lints``; it rejects ``force-warn`` and
# ``expect`` here with "unknown lint level".
_CAP_LEVEL = re.compile(r"allow|warn|deny|forbid")
_LINT_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]*(?:::[A-Za-z][A-Za-z0-9_-]*)*")
_THREADS = re.compile(r"threads=[0-9]{1,4}")
# A cfg is a bare identifier or an identifier with a quoted value, matching
# rustc's ``--cfg`` syntax. Unquoted values are a rustc parse error, so they
# stay admitted rather than being guessed at.
_CFG = re.compile(r'[A-Za-z_][A-Za-z0-9_]*(?:="[^"\\\n\x00]*")?')
_NUMBER = re.compile(r"[0-9]{1,5}")
# The link step is the only reader of either value, so any non-empty text
# without NUL or newline is inert for a query.
_CODEGEN = re.compile(r"(?:link-arg|linker)=[^\x00\n]+")


@dataclasses.dataclass(frozen=True, slots=True)
class _Rule:
    """One option spelling and the check its value must pass.

    A single-dash ``option`` also accepts its value attached to the flag
    (``-Dwarnings``). A double-dash ``option`` also accepts ``--option=VALUE``.
    """

    option: str
    value_pattern: re.Pattern[str]

    def consume(self, arguments: tuple[str, ...], index: int) -> int | None:
        """Parse this option at ``index`` and return the next index.

        Returns
        -------
        int | None
            The first unconsumed index, or ``None`` when the token is not this
            option or its value fails the check.
        """
        argument = arguments[index]
        attach = f"{self.option}=" if self.option.startswith("--") else self.option
        if argument == self.option:
            value = arguments[index + 1] if index + 1 < len(arguments) else None
            next_index = index + 2
        elif argument.startswith(attach):
            value = argument.removeprefix(attach)
            next_index = index + 1
        else:
            return None
        if value is None or self.value_pattern.fullmatch(value) is None:
            return None
        return next_index


_RULES = (
    *(_Rule(flag, _LINT_NAME) for flag in ("-A", "-D", "-F", "-W")),
    _Rule("--cap-lints", _CAP_LEVEL),
    _Rule("-C", _CODEGEN),
    _Rule("-Z", _THREADS),
    _Rule("--cfg", _CFG),
    _Rule("--diagnostic-width", _NUMBER),
)


def consume_estate_flag(arguments: tuple[str, ...], index: int) -> int | None:
    """Consume one reviewed non-compiling flag and return its next index.

    Parameters
    ----------
    arguments : tuple[str, ...]
        The complete probe argument vector.
    index : int
        Position of the token to parse.

    Returns
    -------
    int | None
        The first unconsumed index, or ``None`` when the token is not an
        accepted flag or its value is malformed.

    Examples
    --------
    >>> consume_estate_flag(("-D", "warnings"), 0)
    2
    >>> consume_estate_flag(("-Zthreads=8",), 0)
    1
    >>> consume_estate_flag(("--emit=link",), 0) is None
    True
    """
    if arguments[index] == "--verbose":
        return index + 1
    for rule in _RULES:
        next_index = rule.consume(arguments, index)
        if next_index is not None:
            return next_index
    return None
