"""Invariants of marker classification over arbitrary reports (ADR 014 D4)."""

import hypothesis as hp
import hypothesis.strategies as st
import pytest

from buildlimits.request_marker import parse_marker

SCOPE = "buildlimits-1-g1.scope"

_CGROUPS = st.sampled_from([
    "0::/a/server.service",
    f"0::/a/{SCOPE}",
    f"0::/a/b/{SCOPE}/c",
    "unknown",
    "",
    "0::/x/other.scope",
])
_LINES = st.one_of(
    st.just("probe"),
    _CGROUPS.map(lambda cgroup: f"compile {cgroup}"),
    st.text(max_size=12),
)
_REPORTS = st.lists(_LINES, max_size=12).map(lambda lines: "\n".join(lines) + "\n")


_KEYWORDS = ("probe", "compile")


def _has_record(text: str, keyword: str) -> bool:
    """Say whether any line has ``keyword`` as its first token, as the parser reads."""
    return any(line.partition(" ")[0] == keyword for line in text.splitlines())


def _is_noise(text: str) -> bool:
    """Say whether no line of ``text`` starts with a marker keyword."""
    return not any(_has_record(text, keyword) for keyword in _KEYWORDS)


@hp.example("probe\ncompileX\n")
@hp.given(_REPORTS)
def test_a_report_with_a_compile_is_never_a_hit(report: str) -> None:
    """Only a marker with probes and no compile line can prove a hit."""
    hp.assume(_has_record(report, "compile"))
    assert parse_marker(report, SCOPE) != "probes_only", "a compile is never a hit"


@hp.given(_REPORTS, st.text(min_size=1, max_size=12).filter(lambda t: "\n" not in t))
def test_an_unterminated_final_record_voids_the_report(report: str, tail: str) -> None:
    """A record the shim did not finish may have hidden the compile after it."""
    assert parse_marker(report + tail, SCOPE) == "unreported", "a cut report is void"


@hp.given(_REPORTS)
def test_the_verdict_does_not_depend_on_line_order(report: str) -> None:
    """The shim's lines may interleave in any order across processes."""
    lines = report.splitlines()
    assert parse_marker("\n".join(reversed(lines)) + "\n", SCOPE) == parse_marker(
        report, SCOPE
    ), "reordering never changes the evidence"


@hp.given(
    st.lists(
        st.text(max_size=12).filter(_is_noise),
        max_size=8,
    )
)
def test_a_report_without_probe_or_compile_proves_nothing(lines: list[str]) -> None:
    """Noise alone is unreported, so a shim that could not write makes no hit."""
    assert parse_marker("\n".join(lines) + "\n", SCOPE) == "unreported", (
        "no probe and no compile means nothing was reported"
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("x", True),
        ("probeX", True),
        ("compileX y", True),
        ("x\nprobe", False),
        ("x\rcompile 0::/a", False),
        ("x\u2028probe", False),
        ("x\x0bcompile", False),
        ("probe", False),
    ],
)
def test_noise_is_judged_per_line_with_the_parsers_rule(
    text: str, expected: bool
) -> None:
    """A separator ``splitlines`` honours starts a record, so it is never noise."""
    assert _is_noise(text) is expected, "the filter reads lines as the parser does"
