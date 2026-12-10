"""Classify one request from the evidence it can verify (ADR 014 D4).

The classifier is pure: it holds no clock, file or counter. The shell supplies
three independent facts and this module maps them to one closed result, so the
decision table lives in one place and can be tested exhaustively.
"""

import dataclasses as dc
import typing as typ

if typ.TYPE_CHECKING:
    from buildlimits import outcome_parser, outcome_recorder_types, outcome_vocabulary

type MarkerEvidence = typ.Literal[
    "unreported", "probes_only", "server_compile", "scope_compile"
]
"""What the shim's marker proves about the compiler calls one request made."""

type ExitEvidence = typ.Literal["ok", "failed", "unknown"]
"""How the request's group ended, as the supervisor observed it."""


@dc.dataclass(frozen=True, slots=True)
class RequestEvidence:
    """The two facts the supervisor verifies about one request at its end.

    Attributes
    ----------
    exit : ExitEvidence
        ``ok`` for a zero exit, ``failed`` for a non-zero exit or a signal, and
        ``unknown`` when the supervisor never saw the group's leader end.
    marker : MarkerEvidence
        What the shim reported: nothing, hashing probes only, a compile that
        ran outside the group's own scope, or one that ran inside it.
    """

    exit: ExitEvidence
    marker: MarkerEvidence


@dc.dataclass(frozen=True, slots=True)
class RequestLabel:
    """The closed classification of one request."""

    cache_result: outcome_vocabulary.CacheResult
    reason: outcome_vocabulary.OutcomeReason
    attribution: outcome_recorder_types.AttributionKind


_UNKNOWN_EXIT = RequestLabel("unattributed", "exit_unknown", "none")
UNREPORTED = RequestLabel("unattributed", "shim_unreported", "none")
"""The label of a request that arrived with no evidence at all."""


_MARKER_RESULTS: dict[str, outcome_vocabulary.CacheResult] = {
    "probes_only": "hit",
    "server_compile": "miss",
    "scope_compile": "not_cached",
}


def _request(result: outcome_vocabulary.CacheResult) -> RequestLabel:
    """Build a sound per-request label.

    Returns
    -------
    RequestLabel
        The result attributed to the request itself.
    """
    return RequestLabel(result, "none", "request")


def label_request(
    parser_class: outcome_parser.ParserClass, evidence: RequestEvidence
) -> RequestLabel:
    """Map the argv class, exit and shim evidence to one label.

    The checks run in a fixed order, and each later one is reached only when
    every earlier one holds. A request that did not exit cleanly is never a hit
    or a miss, an argv sccache cannot cache is classified from the argv rather
    than from the compile the client ran for it, and a hit needs positive
    evidence that the shim ran, so a shim that could not report cannot
    manufacture one.

    Parameters
    ----------
    parser_class : ParserClass
        The argv parser's prediction for the request.
    evidence : RequestEvidence
        The verified exit and shim evidence.

    Returns
    -------
    RequestLabel
        The result, its closed reason and its attribution.

    Examples
    --------
    >>> label_request("cacheable", RequestEvidence("ok", "probes_only")).cache_result
    'hit'
    >>> label_request("cacheable", RequestEvidence("ok", "server_compile")).cache_result
    'miss'
    >>> label_request("cacheable", RequestEvidence("ok", "unreported")).reason
    'shim_unreported'
    """
    if evidence.exit == "unknown":
        return _UNKNOWN_EXIT
    if evidence.exit == "failed":
        return _request("failed")
    if parser_class != "cacheable":
        return _request(parser_class)
    result = _MARKER_RESULTS.get(evidence.marker)
    return UNREPORTED if result is None else _request(result)
