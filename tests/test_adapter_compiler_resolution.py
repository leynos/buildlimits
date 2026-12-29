"""The rustc adapter forwards the concrete compiler for the supervisor to wrap."""

import typing as typ

import pytest

from buildlimits import adapter, adapter_proxy

if typ.TYPE_CHECKING:
    from pathlib import Path

    from buildlimits.compiler_resolution import ResolutionRuntime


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
        adapter_proxy,
        "prepare_resolved_environment",
        lambda _runtime, _argv, env, _cwd: {
            **env,
            "BUILD_LIMITS_COMPILER": "/tc/bin/rustc",
        },
    )
    monkeypatch.chdir(tmp_path)

    status = adapter._main(["/p/rustc", "--crate-name", "x"], cacheable=True)

    assert status == 0, "the adapter returns the run's status"
    assert captured[0].env["BUILD_LIMITS_COMPILER"] == "/tc/bin/rustc", captured


def test_proxy_notes_are_attached_at_the_adapter_edge(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The request environment builder resolves; the adapter owns wire notes."""
    captured = _capture_runs(monkeypatch)
    unresolved_environment = {"BUILD_LIMITS_COMPILER_UNRESOLVED": "proxy_unanswered"}

    def prepared(
        runtime: ResolutionRuntime,
        _argv: object,
        _env: object,
        _cwd: object,
    ) -> dict[str, str]:
        """Report one measured lookup through the injected observation port."""
        assert runtime.on_proxy_lookup is not None, "the measurement observer is set"
        runtime.on_proxy_lookup(42)
        return dict(unresolved_environment)

    monkeypatch.setattr(adapter_proxy, "prepare_resolved_environment", prepared)
    monkeypatch.chdir(tmp_path)

    status = adapter._main(
        ["rustc", "-vV"],
        cacheable=True,
        proxy_settings=adapter_proxy.ProxyLookupSettings(
            proxy_identity_factory=lambda: "a" * 32
        ),
    )

    assert status == 0, "the compiler invocation succeeds"
    assert captured[0].env["BUILD_LIMITS_PROXY_MS"] == "42", captured[0].env
    assert captured[0].env["BUILD_LIMITS_PROXY_ID"] == "a" * 32, captured[0].env
    assert captured[0].env["BUILD_LIMITS_COMPILER_UNRESOLVED"] == "proxy_unanswered", (
        captured[0].env
    )


def test_missing_identity_source_keeps_proxy_observation() -> None:
    """An unavailable retry token never removes timing or a failure reason."""
    env = {"BUILD_LIMITS_COMPILER_UNRESOLVED": "proxy_unanswered"}

    def unavailable() -> typ.NoReturn:
        """Simulate a random source that cannot return an identity."""
        message = "random bytes unavailable"
        raise OSError(message)

    warnings: list[str] = []
    observed = adapter_proxy.attach_proxy_observation(
        env, 42, unavailable, warn=warnings.append
    )
    assert warnings == ["buildlimits: proxy retry identity unavailable"], warnings

    assert observed["BUILD_LIMITS_PROXY_MS"] == "42", observed
    assert observed["BUILD_LIMITS_COMPILER_UNRESOLVED"] == "proxy_unanswered", observed
    assert "BUILD_LIMITS_PROXY_ID" not in observed, observed


def test_an_uncacheable_request_is_not_resolved(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Rustdoc and uncached work never pay for a resolution."""
    captured = _capture_runs(monkeypatch)
    monkeypatch.setattr(
        adapter_proxy,
        "prepare_resolved_environment",
        lambda *_a, **_k: pytest.fail("an uncacheable request must not be resolved"),
    )
    monkeypatch.chdir(tmp_path)

    rustdoc_call = ["/p/rustdoc", "x.rs"]
    adapter._main(rustdoc_call, cacheable=False)

    assert "BUILD_LIMITS_COMPILER" not in captured[0].env, "no resolution was sent"


def test_a_cache_layer_is_stripped_before_the_compiler_is_resolved(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``sccache /cargo/bin/rustc`` resolves the rustup proxy, not ``sccache``."""
    captured = _capture_runs(monkeypatch)
    seen: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        adapter_proxy,
        "prepare_resolved_environment",
        lambda _runtime, argv, env, _cwd: seen.append(tuple(argv)) or dict(env),
    )
    monkeypatch.chdir(tmp_path)
    original = ["sccache", "/cargo/bin/rustc", "--crate-name", "x"]

    adapter._main(list(original), cacheable=True)

    assert seen == [("/cargo/bin/rustc", "--crate-name", "x")], "the proxy is resolved"
    assert list(captured[0].argv) == original, "the request identity is unchanged"
