"""Dispatch safe rustc queries outside compile admission."""

import typing as typ
from unittest import mock

import pytest
from rustc_query_support import cargo_probe

from buildlimits import adapter, adapter_invocation, adapter_metrics
from buildlimits.metrics import Metrics
from buildlimits.protocol import Exit

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from conftest import RecordingSink


class _ExecedError(Exception):
    """Stand in for process replacement by ``os.execvpe``."""


class _RecordingJournal:
    """Keep the adapter record and dispatch order for assertions."""

    def __init__(self, events: list[str]) -> None:
        """Bind an event list shared with the fake exec."""
        self.events = events
        self.records: list[dict[str, str]] = []

    def emit(self, record: cabc.Mapping[str, str], **_options: object) -> bool:
        """Keep one record and mark when emission happened."""
        self.records.append(dict(record))
        self.events.append("metric")
        return True

    def close(self) -> None:
        """Record release of the adapter-owned journal transport."""
        self.events.append("close")


def _install_journal(
    monkeypatch: pytest.MonkeyPatch, events: list[str]
) -> _RecordingJournal:
    """Replace the native socket with an ordered in-memory sink."""
    journal = _RecordingJournal(events)
    monkeypatch.setattr(adapter_metrics, "JournalSink", lambda **_kwargs: journal)
    return journal


def _forbid_admission(monkeypatch: pytest.MonkeyPatch, why: str) -> None:
    """Refuse both admission calls, so an exempt query cannot reach the queue.

    Parameters
    ----------
    monkeypatch : pytest.MonkeyPatch
        The test's patcher.
    why : str
        The assertion message, which names the escape this test forbids.
    """
    monkeypatch.setattr(adapter, "in_admitted_scope", lambda _env: False)
    forbidden = mock.Mock(side_effect=AssertionError(why))
    monkeypatch.setattr(adapter, "run", forbidden)
    monkeypatch.setattr(adapter, "connect", forbidden)


@pytest.mark.parametrize("layer", ["sccache", "kache"])
def test_query_dispatch_strips_the_caller_cache_and_preserves_driver_and_environment(
    monkeypatch: pytest.MonkeyPatch, layer: str
) -> None:
    """A safe wrapped query records exemption before directly execing the driver.

    Both cache clients are stripped. A kache-mode probe that reached the backend
    would be queued behind the compile admission it was exempted from, which is
    the whole reason the exemption exists, so the classifier and the exec path
    must treat kache exactly as they treat sccache.
    """
    events: list[str] = []
    journal = _install_journal(monkeypatch, events)
    effective_env = {"PATH": "/tool/bin", "QUERY_TEST": "same mapping"}
    monkeypatch.setattr(
        adapter, "toolchain_environment", lambda _argv, _env, _cwd: effective_env
    )
    _forbid_admission(monkeypatch, "exempt query must bypass admission")
    execvpe = mock.Mock(side_effect=_ExecedError)
    monkeypatch.setattr(adapter.os, "execvpe", execvpe)
    metrics = Metrics(journal, source="adapter")
    clock_calls: list[float] = []

    def clock() -> float:
        """Record access to the caller's monotonic clock port."""
        clock_calls.append(23.0)
        return 23.0

    with pytest.raises(_ExecedError):
        adapter._main(
            [layer, "clippy-driver", "rustc", "-vV"],
            cacheable=True,
            options=adapter.MainOptions(
                exempt_queries=True, metrics=metrics, clock=clock
            ),
        )

    command, argv, env = execvpe.call_args.args
    assert (command, argv) == (
        "clippy-driver",
        ("clippy-driver", "rustc", "-vV"),
    ), "the caller cache client is removed while the verified driver remains"
    assert env is effective_env, "the effective environment is shared with exec"
    assert events == ["metric"], "the caller's port records before failed exec"
    assert execvpe.call_count == 1, "the verified compiler receives the query"
    assert len(journal.records) == 1, "one exemption record is emitted"
    assert journal.records[0]["BUILD_LIMITS_OUTCOME"] == "exempt", (
        "the summary records the exemption"
    )
    assert clock_calls == [23.0], "the exempt-query summary uses the injected clock"


@pytest.mark.parametrize(
    "case",
    [
        (True, True, True, adapter.MainDecision.ADMITTED),
        (False, True, True, adapter.MainDecision.EXEMPT_QUERY),
        (False, False, True, adapter.MainDecision.REQUEST_ADMISSION),
        (False, True, False, adapter.MainDecision.REQUEST_ADMISSION),
    ],
    ids=["admitted-precedes-query", "exempt", "disabled", "unsafe-query"],
)
def test_main_decision_returns_the_selected_adapter_path(
    monkeypatch: pytest.MonkeyPatch,
    case: tuple[bool, bool, bool, adapter.MainDecision],
) -> None:
    """The dispatcher returns one explicit result for each policy outcome."""
    admitted, exempt_queries, is_query, expected = case
    decision = adapter._main_decision(
        admitted=admitted,
        is_query=is_query,
        exempt_queries=exempt_queries,
    )

    assert decision is expected, "the caller gets a typed dispatch decision"


def test_admitted_scope_keeps_precedence_over_query_exemption(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Already-admitted work keeps its original argv and emits no summary."""
    argv = ["rustc", "-vV"]
    monkeypatch.setattr(adapter, "in_admitted_scope", lambda _env: True)
    monkeypatch.setattr(adapter, "is_toolchain_query", pytest.fail)
    monkeypatch.setattr(
        adapter_invocation,
        "AdapterMetrics",
        pytest.fail,
    )
    execvpe = mock.Mock(side_effect=_ExecedError)
    monkeypatch.setattr(adapter.os, "execvpe", execvpe)
    with pytest.raises(_ExecedError):
        adapter._main(
            argv,
            cacheable=True,
            options=adapter.MainOptions(exempt_queries=True),
        )
    command, args, _env = execvpe.call_args.args
    assert (command, tuple(args)) == ("rustc", tuple(argv)), (
        "the admitted path preserves the original arguments"
    )


def test_scope_read_failure_is_reported_at_adapter_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unavailable scope read fails closed before query or admission work."""
    monkeypatch.setattr(
        adapter.cgroups,
        "own_path",
        lambda: None,
    )
    monkeypatch.setattr(adapter, "is_toolchain_query", pytest.fail)
    monkeypatch.setattr(adapter, "run", pytest.fail)
    errors: list[str] = []
    monkeypatch.setattr(adapter, "_stderr", errors.append)

    status = adapter._main(
        ["rustc", "-vV"],
        cacheable=True,
        options=adapter.MainOptions(exempt_queries=True, control=7),
    )

    assert status == adapter.FAILURE_STATUS, "an unreadable scope cannot be guessed"
    assert errors == ["build-limits: scope unavailable"], "report the boundary error"


def test_main_decision_only_uses_supplied_query_results() -> None:
    """Decision selection does not read process state or mutate its inputs."""
    results = {"admitted": False, "is_query": True, "exempt_queries": True}
    original = results.copy()

    decision = adapter._main_decision(**results)

    assert decision is adapter.MainDecision.EXEMPT_QUERY, "select from supplied facts"
    assert results == original, "classification values remain untouched"


@pytest.mark.parametrize(
    ("exempt_queries", "argv"),
    [
        (False, ["rustc", "-vV"]),
        (True, ["rustc", "-vV", "lib.rs"]),
        (True, ["kache", "/toolchain/bin/rustc", "-vV", "lib.rs"]),
    ],
    ids=["default-disabled", "unsafe-query-falls-through", "kache-compile-admitted"],
)
def test_unexempt_invocations_use_normal_admission(
    monkeypatch: pytest.MonkeyPatch, exempt_queries: bool, argv: list[str]
) -> None:
    """The default and every classifier near miss use the admitted runner."""
    monkeypatch.setattr(adapter, "in_admitted_scope", lambda _env: False)
    journal = _install_journal(monkeypatch, [])
    runner = mock.Mock(return_value=Exit(code=17))
    monkeypatch.setattr(adapter, "_request_once", runner)
    options = adapter.MainOptions(exempt_queries=exempt_queries)
    assert adapter._main(argv, cacheable=True, options=options) == 17, (
        "normal admission result passes through"
    )
    (record,) = journal.records
    assert record["BUILD_LIMITS_OUTCOME"] == "completed", "normal admission completed"
    invocation = runner.call_args.args[0]
    assert invocation.argv == argv, "the original argv reaches the normal runner"


def test_main_measures_strict_admission_with_its_clock(
    monkeypatch: pytest.MonkeyPatch, metric_sink: RecordingSink
) -> None:
    """Strict entry records the wait measured by its caller's monotonic clock."""
    monkeypatch.setattr(adapter, "in_admitted_scope", lambda _env: False)
    monkeypatch.setattr(adapter, "toolchain_environment", lambda _argv, _env, _cwd: {})
    now = 17.0
    result = Exit(code=17)

    def request(*_args: object, **_kwargs: object) -> Exit:
        """Simulate two seconds waiting for the terminal compiler status."""
        nonlocal now
        now += 2.0
        return result

    monkeypatch.setattr(adapter, "_request_once", request)
    status = adapter._main(
        ["rustc", "x.rs"],
        cacheable=True,
        options=adapter.MainOptions(
            control=42,
            clock=lambda: now,
            metrics=Metrics(metric_sink, source="adapter"),
        ),
    )
    assert status == result.code, "the strict compiler result passes through"
    assert metric_sink.records[0]["BUILD_LIMITS_WAIT_SECONDS"] == "2.000", (
        "the strict wait uses the injected clock"
    )


def test_exempt_exec_failure_keeps_diagnostic_and_emits_once(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A failed direct exec retains its error and does not emit a second summary."""
    events: list[str] = []
    journal = _install_journal(monkeypatch, events)
    monkeypatch.setattr(
        adapter,
        "toolchain_environment",
        lambda _argv, _env, _cwd: {"PATH": "/tool/bin"},
    )
    _forbid_admission(monkeypatch, "failed query exec must not admit")
    execvpe = mock.Mock(side_effect=FileNotFoundError(2, "No such file or directory"))
    monkeypatch.setattr(adapter.os, "execvpe", execvpe)
    assert (
        adapter._main(
            ["rustc", "-vV"],
            cacheable=True,
            options=adapter.MainOptions(exempt_queries=True),
        )
        == adapter.FAILURE_STATUS
    ), "the existing exec failure status is retained"
    assert capsys.readouterr().err.startswith("build-limits: "), (
        "the error keeps the build-limits prefix"
    )
    assert len(journal.records) == 1 and events.count("metric") == 1, (
        "exec failure does not emit a second summary"
    )
    assert execvpe.call_count == 1, "the missing compiler was attempted once"


@pytest.mark.parametrize(
    "flags",
    [[], ["-D", "warnings", "-Clink-arg=-fuse-ld=mold", "-Zthreads=8"]],
    ids=["baseline-probe", "estate-flag-probe"],
)
def test_target_probe_with_estate_flags_is_recorded_as_exempt(
    monkeypatch: pytest.MonkeyPatch, flags: list[str]
) -> None:
    """A probe carrying estate flags is counted exactly like the bare probe."""
    events: list[str] = []
    journal = _install_journal(monkeypatch, events)
    monkeypatch.setattr(adapter, "toolchain_environment", lambda _a, _e, _c: {})
    _forbid_admission(monkeypatch, "exempt probe must bypass admission")
    execvpe = mock.Mock(side_effect=_ExecedError)
    monkeypatch.setattr(adapter.os, "execvpe", execvpe)
    probe = cargo_probe("x86_64-unknown-linux-gnu")
    arguments = [*probe[:4], *flags, *probe[4:]]

    with pytest.raises(_ExecedError):
        adapter._main(
            ["sccache", "/t/rustc", *arguments],
            cacheable=True,
            options=adapter.MainOptions(exempt_queries=True),
        )

    assert execvpe.call_args.args[1] == ("/t/rustc", *arguments), (
        "the flags reach rustc unchanged and the caller cache client is removed"
    )
    assert [record["BUILD_LIMITS_OUTCOME"] for record in journal.records] == [
        "exempt"
    ], "the probe is counted once as an exempt outcome"
    assert events == ["metric", "close"], "summary is recorded before exec"


def test_unavailable_scope_preserves_ordinary_admission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ordinary work retains admission when its own cgroup cannot be read."""
    monkeypatch.setattr(adapter.cgroups, "own_path", lambda: None)
    calls: list[object] = []
    monkeypatch.setattr(
        adapter, "run", lambda invocation, **_kw: calls.append(invocation) or 0
    )
    assert adapter._main(["rustc", "crate.rs"], cacheable=False) == 0, (
        "ordinary work still requests admission"
    )
    assert len(calls) == 1, "unavailable observation does not bypass admission"
