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


type KacheVerdict = typ.Literal[
    "hit", "miss", "kache_ambiguous", "kache_evidence_missing", "kache_unmapped"
]
"""What the join of kache's event log decided for one request (ADR 014 D8)."""


@dc.dataclass(frozen=True, slots=True)
class KacheEvidence:
    """The two facts the supervisor verifies about one kache request.

    Attributes
    ----------
    exit : ExitEvidence
        How the group ended, as for :class:`RequestEvidence`.
    verdict : KacheVerdict
        A label the event log supports one to one, or the closed reason it
        does not.
    """

    exit: ExitEvidence
    verdict: KacheVerdict


type AnyEvidence = RequestEvidence | KacheEvidence
"""The evidence one request-labelled group can end with."""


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


def _label_kache(evidence: KacheEvidence) -> RequestLabel:
    """Label a kache request from its exit and the event-log verdict.

    The argv class is not consulted: kache caches ``bin`` and incremental
    requests that sccache declines, so an sccache class would mislabel them.

    Returns
    -------
    RequestLabel
        The result and reason, attributed to the request itself.
    """
    if evidence.exit == "unknown":
        return _UNKNOWN_EXIT
    if evidence.exit == "failed":
        return _request("failed")
    if evidence.verdict in {"hit", "miss"}:
        return _request(evidence.verdict)
    return RequestLabel("unattributed", evidence.verdict, "none")


def label_request(
    parser_class: outcome_parser.ParserClass,
    evidence: RequestEvidence | KacheEvidence,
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
    evidence : RequestEvidence | KacheEvidence
        The verified exit and shim or event-log evidence.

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
    if isinstance(evidence, KacheEvidence):
        return _label_kache(evidence)
    if evidence.exit == "unknown":
        return _UNKNOWN_EXIT
    if evidence.exit == "failed":
        return _request("failed")
    if parser_class != "cacheable":
        return _request(parser_class)
    result = _MARKER_RESULTS.get(evidence.marker)
    return UNREPORTED if result is None else _request(result)
