"""Test the admission class rule without compiler syntax or path parsing.

Each branch has a positive witness and each compound rule is checked with
either half missing. An unreadable request supplies no positive evidence.
"""

import pytest

from buildlimits.priority_policy import CompileFacts, PriorityClass, decide


@pytest.mark.parametrize(
    ("facts", "expected"),
    [
        (CompileFacts(), PriorityClass.ORDINARY),
        (CompileFacts(is_proc_macro=True), PriorityClass.GATING),
        (CompileFacts(has_build_script_name=True), PriorityClass.ORDINARY),
        (CompileFacts(is_binary=True), PriorityClass.ORDINARY),
        (
            CompileFacts(has_build_script_name=True, is_binary=True),
            PriorityClass.GATING,
        ),
        (CompileFacts(reads_stdin_only=True), PriorityClass.ORDINARY),
        (CompileFacts(has_confined_outputs=True), PriorityClass.ORDINARY),
        (
            CompileFacts(reads_stdin_only=True, has_confined_outputs=True),
            PriorityClass.GATING,
        ),
    ],
)
def test_priority_from_facts(facts: CompileFacts, expected: PriorityClass) -> None:
    """Require complete evidence for at least one gating rule."""
    assert decide(facts) is expected, "only complete gating evidence earns priority"


def test_the_class_tokens_are_the_metric_vocabulary() -> None:
    """The enum values are the closed tokens the journal and status carry."""
    assert [member.value for member in PriorityClass] == ["gating", "ordinary"], (
        "the metric vocabulary is exactly these two tokens"
    )
