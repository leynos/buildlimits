"""Invariants of marker classification over arbitrary reports (ADR 014 D4)."""

import hypothesis as hp
import hypothesis.strategies as st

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


@hp.given(_REPORTS)
def test_a_report_with_a_compile_is_never_a_hit(report: str) -> None:
    """Only a marker with probes and no compile line can prove a hit."""
    has_compile = any(line.startswith("compile") for line in report.splitlines())
    hp.assume(has_compile)
    assert parse_marker(report, SCOPE) != "probes_only", "a compile is never a hit"


@hp.given(_REPORTS)
def test_the_verdict_does_not_depend_on_line_order(report: str) -> None:
    """The shim's lines may interleave in any order across processes."""
    lines = report.splitlines()
    assert parse_marker("\n".join(reversed(lines)) + "\n", SCOPE) == parse_marker(
        report, SCOPE
    ), "reordering never changes the evidence"


@hp.given(
    st.lists(
        st.text(max_size=12).filter(lambda t: not t.startswith(("probe", "compile"))),
        max_size=8,
    )
)
def test_a_report_without_probe_or_compile_proves_nothing(lines: list[str]) -> None:
    """Noise alone is unreported, so a shim that could not write makes no hit."""
    assert parse_marker("\n".join(lines) + "\n", SCOPE) == "unreported", (
        "no probe and no compile means nothing was reported"
    )
