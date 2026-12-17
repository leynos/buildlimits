"""Decide admission priority from compiler-independent observations.

The request adapter supplies immutable facts. This policy owns the combinations
that identify gating work, independently of argument syntax, filesystem layout,
queue state and the operator's switch. Metrics and status share its two tokens.
"""

import dataclasses as dc
import enum


class PriorityClass(enum.StrEnum):
    """The identifier-free class recorded for every compile."""

    GATING = "gating"
    ORDINARY = "ordinary"


@dc.dataclass(frozen=True, slots=True, kw_only=True)
class CompileFacts:
    """Evidence about one compile, with absent evidence defaulting to false.

    Confined outputs require at least one stated destination and a known
    build output directory. Standard output counts as confined.
    """

    is_proc_macro: bool = False
    has_build_script_name: bool = False
    is_binary: bool = False
    reads_stdin_only: bool = False
    has_confined_outputs: bool = False


def decide(facts: CompileFacts) -> PriorityClass:
    """Identify proc-macros, build-script binaries and feature probes.

    Returns
    -------
    PriorityClass
        The observed class, regardless of whether promotion is enabled.

    Examples
    --------
    >>> decide(CompileFacts(has_build_script_name=True)).value
    'ordinary'
    >>> decide(CompileFacts(has_build_script_name=True, is_binary=True)).value
    'gating'
    """
    is_build_script = facts.has_build_script_name and facts.is_binary
    is_probe = facts.reads_stdin_only and facts.has_confined_outputs
    if any((facts.is_proc_macro, is_build_script, is_probe)):
        return PriorityClass.GATING
    return PriorityClass.ORDINARY
