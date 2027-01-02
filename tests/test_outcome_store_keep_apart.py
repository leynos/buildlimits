"""The writer hands results over by a rule it is given, not one it knows."""

import typing as typ
from unittest import mock

from outcome_shell_test_support import OutcomeWorldOptions, make_outcome_world
from outcome_store_helpers import close_writer, wait_for_salt
from outcome_test_helpers import window_summary

from buildlimits import outcome_store, supervisor_outcomes
from buildlimits.journal_success import JournalPolicy
from buildlimits.outcome_store import StoreWriter

if typ.TYPE_CHECKING:
    from pathlib import Path


def test_the_writer_keeps_apart_only_what_its_rule_says(tmp_path: Path) -> None:
    """A fake rule decides the hand-over; the journal policy is never asked."""
    asked: list[tuple[str, int]] = []

    def keep_apart(reason: str, discarded: int, _seconds: float) -> bool:
        """Record the question and keep every result apart."""
        asked.append((reason, discarded))
        return True

    refuse = AssertionError("the writer consulted the journal policy")
    with mock.patch.object(JournalPolicy, "keeps_apart", side_effect=refuse):
        writer = StoreWriter(tmp_path / "outcomes.jsonl", keep_apart=keep_apart)
        wait_for_salt(writer)
        writer.append(window_summary())
        writer.append(window_summary())
        close_writer(writer)
        results = writer.take_results()

    appends = [result.events for result in results if result.operation == "append"]
    assert appends == [1, 1], "each was handed over on its own"
    assert ("none", 0) in asked, "the rule was asked"
    assert not hasattr(outcome_store, "JournalPolicy"), "the writer imports no policy"


def test_a_writer_given_no_rule_groups_every_result(tmp_path: Path) -> None:
    """Grouping is what bounds the memory a busy or failing store can take."""
    writer = StoreWriter(tmp_path / "outcomes.jsonl")
    wait_for_salt(writer)
    writer.append(window_summary())
    writer.append(window_summary())
    close_writer(writer)

    appends = [r.events for r in writer.take_results() if r.operation == "append"]
    assert appends == [2], "one record stands for both"


def test_the_production_shell_gives_the_writer_the_policy_rule(
    tmp_path: Path,
) -> None:
    """Without it a slow operation would be lost inside a summary."""
    with mock.patch.object(
        supervisor_outcomes, "StoreWriter", wraps=StoreWriter
    ) as built:
        options = OutcomeWorldOptions(real_writer=True, record_mode="summary")
        make_outcome_world(tmp_path, options).shell.close()

    assert built.call_args.kwargs["keep_apart"] == JournalPolicy.keeps_apart, (
        "the policy decides what is kept apart"
    )


def test_each_result_is_handed_over_once(tmp_path: Path) -> None:
    """Taking the results removes them, so nothing is reported twice."""
    writer = StoreWriter(tmp_path / "outcomes.jsonl")
    wait_for_salt(writer)
    writer.append(window_summary())
    close_writer(writer)

    first = writer.take_results()

    assert [r.operation for r in first].count("append") == 1, "handed over"
    assert writer.take_results() == (), "and not again"
