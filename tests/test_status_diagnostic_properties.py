"""Generated diagnostic evidence and stable status document contracts."""

import ast
import dataclasses as dc
import typing as typ

if typ.TYPE_CHECKING:
    from syrupy.assertion import SnapshotAssertion

from hypothesis import example, given
from hypothesis import strategies as st
from status_snapshot_helpers import idle_snapshot

from buildlimits import status_readiness
from buildlimits.recovery_transaction import Transaction
from buildlimits.status_render import render
from buildlimits.status_snapshot import project


@given(raw=st.text(max_size=800))
@example(raw="\n\r\x1b\x00☃" + "x" * 500)
@example(raw="'quoted' \\ literal")
def test_diagnostics_preserve_raw_evidence_and_escape_one_line(raw: str) -> None:
    """Projection caps the wire text, and rendering escapes its content once."""
    transaction = Transaction("automatic", diagnostic_text=raw)
    baseline = idle_snapshot()
    sample = dc.replace(
        baseline,
        recovery=dc.replace(
            baseline.recovery, diagnostic_text=transaction.diagnostic_text
        ),
    )
    document = project(sample, readiness=status_readiness.classify(sample))
    recovery = document["cache_recovery"]
    assert isinstance(recovery, dict), "recovery is a structured object"
    assert recovery["last_fault"] == raw[:400], (
        "cap characters without transforming them"
    )
    assert transaction.diagnostic_text == raw, "projection preserves complete evidence"
    prefix = "cache recovery last fault: "
    lines = [line for line in render(document).splitlines() if line.startswith(prefix)]
    if not raw:
        assert not lines, "an empty diagnostic adds no human line"
        return
    assert len(lines) == 1, "control characters cannot create additional lines"
    escaped = lines[0].removeprefix(prefix)
    assert escaped == ascii(raw[:400])[1:-1], "the human boundary escapes exactly once"
    quote = ascii(raw[:400])[0]
    assert ast.literal_eval(quote + escaped + quote) == raw[:400], (
        "one decode recovers the raw capped diagnostic"
    )
    assert all(32 <= ord(char) < 127 for char in escaped), (
        "human diagnostics are printable"
    )
    render(document)
    assert recovery["last_fault"] == raw[:400], "rendering leaves the raw input intact"


def test_unspecified_pool_preserves_legacy_document() -> None:
    """An unspecified backend omits the three optional pool provenance keys."""
    sample = idle_snapshot()
    document = project(
        dc.replace(sample, pool=dc.replace(sample.pool, backend=None)),
        readiness=status_readiness.classify(
            dc.replace(sample, pool=dc.replace(sample.pool, backend=None))
        ),
    )
    assert not {"pool_backend", "pool_scope", "capacity_source"} & document.keys(), (
        "legacy status retains its public field set"
    )


def test_fixed_status_document(snapshot: SnapshotAssertion) -> None:
    """A fixed host-free document makes public field changes visible in review."""
    document = project(
        idle_snapshot(), readiness=status_readiness.classify(idle_snapshot())
    )
    assert document["held"] == 0, "the fixture represents idle admission"
    assert document == snapshot, "preserve the complete stable JSON field set"
