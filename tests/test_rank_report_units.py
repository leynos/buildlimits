"""Independent contracts for report I/O, parsing and injected delivery."""

import tempfile
import typing as typ
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from buildlimits.rank_refusal_parser import parse_refusals
from buildlimits.rank_refusal_reporter import RefusalReporter
from buildlimits.rank_report_channel import RankReportChannel
from buildlimits.ranking_policy import Ranking
from buildlimits.request_labels import RankingOnly

if typ.TYPE_CHECKING:
    from cache_recovery_harness import HarnessFactory


def test_channel_preserves_primary_evidence_when_reserve_is_missing(
    tmp_path: Path,
) -> None:
    """One broken channel returns a typed error alongside surviving evidence."""
    channel = RankReportChannel(tmp_path / "report")
    channel.prepare()
    channel.reserve.unlink()
    channel.report.write_bytes(b"invalid\n")
    result = channel.take_new()
    assert result.data == b"invalid\n", "read the surviving primary channel"
    assert result.failure is not None, "channel loss is explicit"
    assert result.failure.operation == "reserve", "failure names only the boundary"


def test_channel_retains_the_original_poll_and_lifetime_budgets(tmp_path: Path) -> None:
    """Repeated polling reads at most the bytes the writer can promise."""
    channel = RankReportChannel(tmp_path / "report")
    channel.prepare()
    channel.report.write_bytes(b"x" * 2048)
    assert len(channel.take_new().data) == 512, "one bounded poll"
    assert len(channel.take_new().data) == 512, "the second half of the lifetime cap"
    assert channel.take_new().data == b"", "exhaustion cannot consume later records"


@given(
    appends=st.lists(
        st.tuples(
            st.integers(min_value=0, max_value=2048),
            st.integers(min_value=1, max_value=4),
        ),
        min_size=1,
        max_size=12,
    )
)
def test_generated_append_and_poll_points_keep_the_lifetime_budget(
    appends: list[tuple[int, int]],
) -> None:
    """Generated append and poll interleavings return one bounded file prefix."""
    with tempfile.TemporaryDirectory() as temporary:
        channel = RankReportChannel(Path(temporary) / "report")
        channel.prepare()
        written = bytearray()
        returned = bytearray()
        previous_length = 0

        for append_index, (append_size, poll_count) in enumerate(appends):
            chunk = bytes([append_index % 256]) * append_size
            with channel.report.open("ab", buffering=0) as report:
                report.write(chunk)
            written.extend(chunk)

            for _ in range(poll_count):
                expected = min(len(written), previous_length + 512, 1024)
                returned.extend(channel.take_new().data)
                assert len(returned) == expected, "each poll reads what is due"
                assert len(returned) <= 1024, "the lifetime report budget is fixed"
                assert returned == written[: len(returned)], (
                    "consumption remains a prefix of bytes actually written"
                )
                previous_length = len(returned)


@pytest.mark.parametrize("split", range(14))
def test_parser_preserves_records_across_every_split(split: int) -> None:
    """Pure parsing retains partial records and emits each reason once."""
    data = b"invalid\nother\n"
    pending, first = parse_refusals(b"", data[:split])
    remaining, second = parse_refusals(pending, data[split:])
    assert not remaining, "complete input leaves no partial record"
    assert first + second == ("invalid", "other"), "splitting changes no reason"


def test_reporter_has_independent_preparation_and_refusal_warnings() -> None:
    """Injected delivery sees one warning from each budget."""
    messages: list[str] = []
    reporter = RefusalReporter(650, None, messages.append)
    reporter.preparation_failed()
    reporter.preparation_failed()
    reporter.observe("invalid")
    reporter.observe("other")
    preparation, refusal = messages
    assert "cannot be prepared" in preparation, "preparation has its own warning"
    assert "reason=invalid" in refusal, "the first refusal fixes diagnostic context"


def test_poll_failure_is_reported_once_without_stopping_supervision(
    tmp_path: Path,
    recovery_harnesses: HarnessFactory,
) -> None:
    """A broken primary report reaches the supervisor boundary and stays fail-open."""
    harness = recovery_harnesses.build()
    warnings: list[str] = []
    ranking = Ranking(
        650, tmp_path / "report", RefusalReporter(650, None, warnings.append)
    )
    ranking.prepare_request({})
    harness.supervisor.groups.labels = RankingOnly(tmp_path, ranking=ranking)
    ranking.report.unlink()
    harness.tick()
    harness.tick()
    (warning,) = warnings
    assert "primary report cannot be read" in warning, "bound repeated failure logs"
    assert harness.supervisor.admission.healthy, (
        "a report failure leaves admission available"
    )


@given(
    records=st.lists(
        st.sampled_from([b"invalid", b"other", b"unexpected"]), max_size=30
    ),
    choice=st.data(),
)
def test_generated_record_splits_preserve_order_and_bounded_reasons(
    records: list[bytes], choice: st.DataObject
) -> None:
    """Every generated split preserves each complete record exactly once."""
    data = b"".join(record + b"\n" for record in records)
    split = choice.draw(st.integers(min_value=0, max_value=len(data)))
    pending, first = parse_refusals(b"", data[:split])
    tail, second = parse_refusals(pending, data[split:])
    expected = tuple(
        "invalid" if record == b"invalid" else "other" for record in records
    )
    assert first + second == expected, "each bounded reason retains record order"
    assert tail == b"", "generated input ends at a complete record boundary"
