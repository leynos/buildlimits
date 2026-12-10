"""The rustc adapter forwards the concrete compiler for the supervisor to wrap."""

import typing as typ

import pytest

from buildlimits import adapter

if typ.TYPE_CHECKING:
    from pathlib import Path


def _capture_runs(monkeypatch: pytest.MonkeyPatch) -> list[adapter.Invocation]:
    """Replace the adapter's run with a recorder that always succeeds."""
    captured: list[adapter.Invocation] = []
    monkeypatch.setattr(
        adapter, "run", lambda invocation: captured.append(invocation) or 0
    )
    return captured


def test_a_cacheable_request_carries_the_resolved_compiler(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The adapter names the compiler in the request environment."""
    captured = _capture_runs(monkeypatch)
    monkeypatch.setattr(
        adapter,
        "request_environment",
        lambda argv, env, cwd, **_k: {**env, "BUILD_LIMITS_COMPILER": "/tc/bin/rustc"},
    )
    monkeypatch.chdir(tmp_path)

    status = adapter._main(["/p/rustc", "--crate-name", "x"], cacheable=True)

    assert status == 0, "the adapter returns the run's status"
    assert captured[0].env["BUILD_LIMITS_COMPILER"] == "/tc/bin/rustc", captured


def test_an_uncacheable_request_is_not_resolved(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Rustdoc and uncached work never pay for a resolution."""
    captured = _capture_runs(monkeypatch)
    monkeypatch.setattr(
        adapter,
        "request_environment",
        lambda *_a, **_k: pytest.fail("an uncacheable request must not be resolved"),
    )
    monkeypatch.chdir(tmp_path)

    rustdoc_call = ["/p/rustdoc", "x.rs"]
    adapter._main(rustdoc_call, cacheable=False)

    assert "BUILD_LIMITS_COMPILER" not in captured[0].env, "no resolution was sent"
