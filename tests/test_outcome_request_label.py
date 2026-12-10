"""The closed classification of one request from the evidence it can verify."""

import typing as typ

import pytest
from hypothesis import given
from hypothesis import strategies as st

from buildlimits import outcome_request_label

if typ.TYPE_CHECKING:
    from buildlimits import outcome_parser

_MARKERS: tuple[outcome_request_label.MarkerEvidence, ...] = (
    "unreported",
    "probes_only",
    "server_compile",
    "scope_compile",
)
_EXITS: tuple[outcome_request_label.ExitEvidence, ...] = ("ok", "failed", "unknown")
_PARSERS: tuple[outcome_parser.ParserClass, ...] = (
    "cacheable",
    "not_compile",
    "declined",
)


def _classify(
    parser: outcome_parser.ParserClass,
    exit_: outcome_request_label.ExitEvidence,
    marker: outcome_request_label.MarkerEvidence,
) -> outcome_request_label.RequestLabel:
    """Classify one request from its three independent pieces of evidence."""
    evidence = outcome_request_label.RequestEvidence(exit=exit_, marker=marker)
    return outcome_request_label.label_request(parser, evidence)


@pytest.mark.parametrize(
    ("evidence", "expected"),
    [
        (("cacheable", "ok", "probes_only"), ("hit", "none", "request")),
        (("cacheable", "ok", "server_compile"), ("miss", "none", "request")),
        (("cacheable", "ok", "scope_compile"), ("not_cached", "none", "request")),
        (
            ("cacheable", "ok", "unreported"),
            ("unattributed", "shim_unreported", "none"),
        ),
        (("cacheable", "failed", "probes_only"), ("failed", "none", "request")),
        (("cacheable", "failed", "server_compile"), ("failed", "none", "request")),
        (("cacheable", "failed", "unreported"), ("failed", "none", "request")),
        (
            ("cacheable", "unknown", "probes_only"),
            ("unattributed", "exit_unknown", "none"),
        ),
        (("declined", "ok", "scope_compile"), ("declined", "none", "request")),
        (("declined", "ok", "unreported"), ("declined", "none", "request")),
        (("not_compile", "ok", "unreported"), ("not_compile", "none", "request")),
        (("declined", "failed", "scope_compile"), ("failed", "none", "request")),
    ],
)
def test_each_combination_of_evidence_has_one_label(
    evidence: tuple[
        outcome_parser.ParserClass,
        outcome_request_label.ExitEvidence,
        outcome_request_label.MarkerEvidence,
    ],
    expected: tuple[str, str, str],
) -> None:
    """The table in ADR 014 D4 is the whole contract."""
    label = _classify(*evidence)

    assert (label.cache_result, label.reason, label.attribution) == expected, evidence


def test_a_declined_argv_is_never_labelled_a_miss() -> None:
    """The client runs a request sccache cannot cache; that is not a server miss."""
    label = _classify("declined", "ok", "scope_compile")

    assert label.cache_result == "declined", "classified from the argv, not the marker"


@given(st.sampled_from(_PARSERS), st.sampled_from(_EXITS), st.sampled_from(_MARKERS))
def test_a_hit_or_miss_needs_a_clean_exit_and_positive_evidence(
    parser: outcome_parser.ParserClass,
    exit_: outcome_request_label.ExitEvidence,
    marker: outcome_request_label.MarkerEvidence,
) -> None:
    """No combination invents a label from silence, failure or a refused argv."""
    label = _classify(parser, exit_, marker)

    if label.cache_result in {"hit", "miss"}:
        assert parser == "cacheable", "only a cacheable argv can hit or miss"
        assert exit_ == "ok", "a failed or unknown exit is never a label"
        assert marker in {"probes_only", "server_compile"}, (
            "a label needs a shim report, so silence is never a hit"
        )


@given(st.sampled_from(_PARSERS), st.sampled_from(_EXITS), st.sampled_from(_MARKERS))
def test_an_unknown_outcome_always_names_its_closed_reason(
    parser: outcome_parser.ParserClass,
    exit_: outcome_request_label.ExitEvidence,
    marker: outcome_request_label.MarkerEvidence,
) -> None:
    """``unattributed`` carries a reason and no attribution; a label carries none."""
    label = _classify(parser, exit_, marker)

    if label.cache_result == "unattributed":
        assert label.reason in {"shim_unreported", "exit_unknown"}, label
        assert label.attribution == "none", label
    else:
        assert label.reason == "none", label
        assert label.attribution == "request", label
