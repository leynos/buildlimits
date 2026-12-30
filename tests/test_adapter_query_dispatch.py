"""Dispatch safe rustc queries outside compile admission."""

import typing as typ
from unittest import mock

import pytest
from rustc_query_support import cargo_probe

from buildlimits import adapter, adapter_metrics

if typ.TYPE_CHECKING:
    import collections.abc as cabc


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
    with pytest.raises(_ExecedError):
        adapter._main(
            [layer, "clippy-driver", "rustc", "-vV"],
            cacheable=True,
            exempt_queries=True,
        )

    command, argv, env = execvpe.call_args.args
    assert (command, argv) == (
        "clippy-driver",
        ("clippy-driver", "rustc", "-vV"),
    ), "the caller cache client is removed while the verified driver remains"
    assert env is effective_env, "the effective environment is shared with exec"
    assert events == ["metric", "close"], "summary is recorded before failed exec"
    assert execvpe.call_count == 1, "the verified compiler receives the query"
    assert len(journal.records) == 1, "one exemption record is emitted"
    assert journal.records[0]["BUILD_LIMITS_OUTCOME"] == "exempt", (
        "the summary records the exemption"
    )


def test_admitted_scope_keeps_precedence_over_query_exemption(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Already-admitted work keeps its original argv and emits no summary."""
    argv = ["rustc", "-vV"]
    monkeypatch.setattr(adapter, "in_admitted_scope", lambda _env: True)
    monkeypatch.setattr(
        adapter,
        "is_toolchain_query",
        pytest.fail,
    )
    monkeypatch.setattr(
        adapter,
        "AdapterMetrics",
        pytest.fail,
    )
    execvpe = mock.Mock(side_effect=_ExecedError)
    monkeypatch.setattr(adapter.os, "execvpe", execvpe)
    with pytest.raises(_ExecedError):
        adapter._main(argv, cacheable=True, exempt_queries=True)
    command, args, _env = execvpe.call_args.args
    assert (command, tuple(args)) == ("rustc", tuple(argv)), (
        "the admitted path preserves the original arguments"
    )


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
    captured: list[adapter.Invocation] = []

    def record(
        invocation: adapter.Invocation, *, observation: adapter.RunObservation
    ) -> int:
        """Capture the request rather than opening a supervisor connection."""
        assert observation.failure_diagnostic is not None, (
            "the CLI observes terminal errors"
        )
        captured.append(invocation)
        return 17

    monkeypatch.setattr(adapter, "run", record)
    assert adapter._main(argv, cacheable=True, exempt_queries=exempt_queries) == 17, (
        "normal admission result passes through"
    )
    assert len(captured) == 1 and captured[0].argv == argv, (
        "the original argv reaches the normal runner"
    )


def test_exempt_exec_failure_keeps_diagnostic_and_emits_once(
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    progress_writer,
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
    monkeypatch.setattr(adapter, "ProgressWriter", lambda _stream: progress_writer)
    assert (
        adapter._main(["rustc", "-vV"], cacheable=True, exempt_queries=True)
        == adapter.FAILURE_STATUS
    ), "the existing exec failure status is retained"
    assert progress_writer.wait(5), "diagnostic delivered"
    assert capfd.readouterr().err.startswith("build-limits: "), (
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
            ["sccache", "/t/rustc", *arguments], cacheable=True, exempt_queries=True
        )

    assert execvpe.call_args.args[1] == ("/t/rustc", *arguments), (
        "the flags reach rustc unchanged and the caller cache client is removed"
    )
    assert [record["BUILD_LIMITS_OUTCOME"] for record in journal.records] == [
        "exempt"
    ], "the probe is counted once as an exempt outcome"
    assert events == ["metric", "close"], "summary is recorded before exec"
