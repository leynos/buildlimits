"""Read the matrix artefacts ``make model-check`` writes.

The checker run is expensive and its bounds are the plan's, so the Makefile
target owns it; judging the result is cheap and reads what that run wrote. Cheap
is not unconditional: every test that reads an artefact carries the ``fizzbee``
marker, so the ordinary suite skips it unless ``BUILD_LIMITS_MODEL_CHECK=1``,
and an opted-in run with no results file fails rather than skips — a skip would
report a matrix that was never run as a pass. The two materializer checks in
:mod:`tests.test_model_check_e2e` need no artefact and stay in the ordinary
suite.

That leaves one question the judgement cannot answer by itself: whether the
file it just read describes the model it just loaded. Reading is therefore part
of the judgement, and it lives here so both the end-to-end module and any
future reader share one definition of where the artefacts are and when one is
too old to trust.
"""

import json
import typing as typ
from pathlib import Path

import pytest

type Record = dict[str, object]
"""One matrix row: the property or probe a run judged, and its outcome."""

ROOT = Path(__file__).resolve().parents[1]
"""The checkout root, which is where ``make model-check`` writes its results."""

MODELS = {
    "coupling": ROOT / "models" / "admission" / "coupling",
    "transaction": ROOT / "models" / "admission" / "transaction",
    "priority": ROOT / "models" / "admission" / "priority",
}
"""The W1 model directories, each the source its artefact must postdate."""

_TRACES = "traces"
"""The directory ``--save-traces`` writes under a model, which is output."""


def fixpoint_record(records: list[Record]) -> Record:
    """Return the single ``fixpoint`` record an artefact carried.

    Parameters
    ----------
    records : list[Record]
        The decoded records the artefact carried.

    Returns
    -------
    Record
        The one record whose subject is ``fixpoint``.

    Examples
    --------
    >>> fixpoint_record([{"subject": "matrix"}, {"subject": "fixpoint"}])
    {'subject': 'fixpoint'}
    """
    (record,) = [entry for entry in records if entry["subject"] == "fixpoint"]
    return record


def doubled_failure(records: list[Record]) -> tuple[object, object, object, object]:
    """Return the fields that identify an artefact's doubled-bound failure.

    Two tests read the same failure record for different reasons: the
    end-to-end module checks that the counterexample survived the process's
    non-zero exit, and the in-process module checks that the run's diagnostic
    was kept. Both need the record to identify itself the same way first, and
    a second copy of these assertions would be a place for the two to drift
    apart. The reader returns the fields rather than asserting them because
    this module is linted as production code, where ``assert`` is banned; each
    caller compares the tuple and supplies its own message.

    Parameters
    ----------
    records : list[Record]
        The decoded records the artefact carried.

    Returns
    -------
    tuple[object, object, object, object]
        The configuration, stage, bound and ``met`` flag of the single
        ``fixpoint`` record, in that order.

    Examples
    --------
    >>> doubled_failure(
    ...     [
    ...         {"subject": "matrix", "met": True},
    ...         {
    ...             "subject": "fixpoint",
    ...             "configuration": "head",
    ...             "stage": "doubled",
    ...             "bound": 16,
    ...             "met": False,
    ...         },
    ...     ]
    ... )
    ('head', 'doubled', 16, False)
    """
    record = fixpoint_record(records)
    return (
        record["configuration"],
        record["stage"],
        record["bound"],
        record["met"],
    )


def read_records(model: str) -> list[Record]:
    """Return one model's matrix artefact records.

    Parameters
    ----------
    model : str
        The model directory's name, a key of :data:`MODELS`.

    Returns
    -------
    list[dict[str, object]]
        The decoded array ``modelcheck check --json`` wrote for that model.

    Notes
    -----
    An absent or stale artefact fails rather than skips: a skip would report a
    matrix that was not run against the source under test as a pass.
    """
    directory = MODELS[model]
    results = ROOT / ".model-check" / f"{model}.json"
    if not results.exists():
        pytest.fail(
            f"{results} is missing; run `make model-check` before this suite",
            pytrace=False,
        )
    sources = [
        path.stat().st_mtime
        for path in directory.rglob("*")
        # ``traces/`` is this run's own output, written after the records;
        # only the model's sources can make the artefact stale.
        if _TRACES not in path.relative_to(directory).parts
    ]
    if not sources:
        pytest.fail(
            f"{directory} holds no source to date the artefact by; "
            "the model checkout is incomplete",
            pytrace=False,
        )
    if results.stat().st_mtime < max(sources):
        pytest.fail(
            f"{results} is older than the model; run `make model-check` again",
            pytrace=False,
        )
    return typ.cast("list[Record]", json.loads(results.read_text(encoding="utf-8")))
