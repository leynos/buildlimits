"""Exercise the adapter's strict lease entry and invocation boundary."""

import os
import socket
import typing as typ
from pathlib import Path
from unittest import mock

from buildlimits import adapter
from buildlimits.lease_custody import CONTROL, LEASES

if typ.TYPE_CHECKING:
    import pytest


def test_main_disables_cache_and_preserves_strict_control(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The adapter invocation carries an explicit uncached custody role."""
    monkeypatch.setattr(adapter, "in_admitted_scope", lambda _env: False)
    monkeypatch.setattr(
        adapter, "prepare_request_environment", lambda _argv, env, _cwd: env
    )
    runner = mock.Mock(return_value=0)
    monkeypatch.setattr(adapter, "run", runner)

    assert adapter._main(["rustc", "x.rs"], cacheable=True, control=42) == 0, (
        "the fake request completes"
    )
    runner.assert_called_once()
    (invocation,) = runner.call_args.args
    assert not invocation.cacheable and invocation.lease_control == 42, (
        "a custody channel forces the cache off and remains explicit"
    )


def test_entry_passes_a_valid_offer_to_main(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Entry validation passes the private custody socket to the request path."""
    path = tmp_path / "lease"
    path.touch()
    control, producer = socket.socketpair(type=socket.SOCK_SEQPACKET)
    lease = os.open(path, os.O_RDONLY)
    try:
        monkeypatch.delenv(CONTROL, raising=False)
        monkeypatch.delenv(LEASES, raising=False)
        monkeypatch.setenv(CONTROL, f"v1:{control.fileno()}")
        monkeypatch.setenv(LEASES, f"v1:{lease}")
        monkeypatch.setattr(adapter.sys, "argv", ["build-limits-rustc", "rustc"])
        captured: dict[str, object] = {}

        def fake_main(
            argv: list[str],
            *,
            cacheable: bool,
            exempt_queries: bool = False,
            control: int | None = None,
        ) -> int:
            """Record the validated strict offer."""
            captured.update(
                argv=argv,
                cacheable=cacheable,
                exempt_queries=exempt_queries,
                control=control,
            )
            return 0

        monkeypatch.setattr(adapter, "_main", fake_main)

        assert adapter.rustc_main() == 0, "the entry result passes through"
        assert captured["argv"] == ["rustc"], "the compiler argv reaches dispatch"
        assert captured["cacheable"] is True, "the caller's cacheable flag is preserved"
        assert captured["exempt_queries"] is False, "the request is not a query"
        assert captured["control"] == control.fileno(), (
            "the validated control role reaches dispatch"
        )
    finally:
        os.close(lease)
        control.close()
        producer.close()


def test_entry_reports_an_invalid_offer_before_main(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Malformed handoff data is refused at the adapter boundary."""
    monkeypatch.delenv(CONTROL, raising=False)
    monkeypatch.delenv(LEASES, raising=False)
    monkeypatch.setenv(LEASES, "v2:3")
    monkeypatch.setattr(adapter.sys, "argv", ["build-limits-rustc", "rustc"])

    monkeypatch.setattr(
        adapter,
        "_main",
        mock.Mock(side_effect=AssertionError("invalid offers must not reach _main")),
    )

    assert adapter.rustc_main() == adapter.FAILURE_STATUS, (
        "invalid handoff data returns the adapter failure status"
    )
    assert capsys.readouterr().err == "build-limits: invalid resource lease offer\n", (
        "the diagnostic stays bounded and omits descriptor numbers"
    )
