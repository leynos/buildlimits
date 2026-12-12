"""How a kache verdict becomes a label, and how it differs from sccache's."""

import typing as typ

import pytest

from buildlimits import outcome_parser
from buildlimits import outcome_request_label as label
from buildlimits.outcome_request_label import KacheEvidence


def _evidence(exit_: str, verdict: str) -> KacheEvidence:
    """Build evidence from plain strings the parametrization supplies."""
    return KacheEvidence(
        typ.cast("label.ExitEvidence", exit_),
        typ.cast("label.KacheVerdict", verdict),
    )


_VERDICTS = (
    "hit",
    "miss",
    "kache_ambiguous",
    "kache_evidence_missing",
    "kache_unmapped",
)


@pytest.mark.parametrize(
    ("verdict", "expected"),
    [
        ("hit", ("hit", "none", "request")),
        ("miss", ("miss", "none", "request")),
        ("kache_ambiguous", ("unattributed", "kache_ambiguous", "none")),
        ("kache_evidence_missing", ("unattributed", "kache_evidence_missing", "none")),
        ("kache_unmapped", ("unattributed", "kache_unmapped", "none")),
    ],
)
def test_a_clean_exit_takes_the_joins_verdict(
    verdict: str, expected: tuple[str, str, str]
) -> None:
    """A successful kache request is labelled exactly as the join decided."""
    result = label.label_request("cacheable", _evidence("ok", verdict))
    assert (result.cache_result, result.reason, result.attribution) == expected, (
        "A successful kache request is labelled exactly as the join decided"
    )


@pytest.mark.parametrize("verdict", _VERDICTS)
def test_a_failed_exit_is_failed_whatever_the_log_says(verdict: str) -> None:
    """The exit status outranks any event, as it does for sccache."""
    result = label.label_request("cacheable", _evidence("failed", verdict))
    assert (result.cache_result, result.attribution) == ("failed", "request"), (
        "The exit status outranks any event, as it does for sccache"
    )


@pytest.mark.parametrize("verdict", _VERDICTS)
def test_an_unknown_exit_is_never_labelled(verdict: str) -> None:
    """A group whose leader the supervisor never saw end is withheld."""
    result = label.label_request("cacheable", _evidence("unknown", verdict))
    assert (result.cache_result, result.reason) == ("unattributed", "exit_unknown"), (
        "A group whose leader the supervisor never saw end is withheld"
    )


@pytest.mark.parametrize("parser", ["declined", "not_compile"])
def test_sccache_argv_classes_do_not_apply_to_kache(parser: str) -> None:
    """Kache caches ``bin`` and incremental requests, so argv does not decline them."""
    result = label.label_request(
        typ.cast("outcome_parser.ParserClass", parser), _evidence("ok", "miss")
    )
    assert result.cache_result == "miss", (
        "Kache caches ``bin`` and incremental requests, so argv does not decline them"
    )
