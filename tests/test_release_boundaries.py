"""Release planning and timeout diagnostics preserve their effect boundaries.

These tests isolate release_recovery planning from the command effects in
release_commands and release_assets_cli, including index transfer retries.
"""

import asyncio
from pathlib import Path
from unittest import mock

import pytest

from scripts import release_assets_cli as cli
from scripts import release_commands as commands
from scripts import release_recovery as recovery
from scripts.release_assets import ReleaseAssetError
from scripts.release_gateway import ReleaseAdapter


def test_planning_has_no_external_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Plan absent files without creating or downloading them."""
    runner = mock.Mock(
        side_effect=AssertionError("planning invoked an external client")
    )
    monkeypatch.setattr(ReleaseAdapter, "download", runner)
    files = (tmp_path / "absent.whl",)
    assets: dict[str, str | None] = {files[0].name: "a" * 64}
    plan = recovery.plan_recovery("v1", files, {}, assets)
    runner.assert_not_called()
    assets.clear()
    assert plan.sources == {files[0].name: "GitHub"}, "select from supplied metadata"
    assert plan.assets, "snapshot inventory before external mutation"
    assert not list(tmp_path.iterdir()), "planning creates no files"


def test_timeout_diagnostic_is_labelled_and_private(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Name a stalled client's budget without leaking its arguments."""

    class StalledCommand:
        """A client that never returns before its deadline."""

        def __call__(self, *_arguments: str) -> StalledCommand:
            """Preserve the runner invocation shape."""
            return self

        async def run(self) -> None:
            """Remain pending until timeout cancellation."""
            await asyncio.Event().wait()

    monkeypatch.setattr(commands.sh, "make", lambda *_args, **_kwargs: StalledCommand())
    with pytest.raises(ReleaseAssetError, match="gh client timed out after") as caught:
        commands.run_command(["gh", "private-token"], timeout=0.001)
    assert "private-token" not in str(caught.value), "arguments remain private"


def test_index_exhaustion_reports_attempts_and_elapsed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing index files report the duration of the entire retry window."""
    monkeypatch.setattr(cli, "_fetch_index_once", lambda _url: (404, ""))
    readings = iter([10.0, 65.0])
    sleeps: list[float] = []
    with pytest.raises(ReleaseAssetError, match=r"attempts=12 elapsed_seconds=55\.000"):
        cli._read_index(
            "https://example.test/",
            ["missing.whl"],
            sleep=sleeps.append,
            clock=lambda: next(readings),
        )
    assert len(sleeps) == 11, "sleep only between attempts"


def test_index_retry_discards_a_partial_body(monkeypatch: pytest.MonkeyPatch) -> None:
    """A successful retry returns only the final JSON document."""
    complete = '{"files": []}'
    destinations: list[Path] = []

    def interrupted(args: list[str]) -> commands.Result:
        """Model curl truncating a seekable output but appending to stdout."""
        partial = complete[:5]
        if "--output" not in args:
            return commands.Result(0, partial + complete + "\n200", "")
        path = Path(args[args.index("--output") + 1])
        destinations.append(path)
        path.write_text(partial, encoding="utf-8")
        path.write_text(complete, encoding="utf-8")
        return commands.Result(0, "\n200", "")

    monkeypatch.setattr(cli, "run_command", interrupted)
    for _ in range(2):
        response = cli._fetch_index_once("https://pypi.org/simple/buildlimits/")
        assert response == (200, complete), "the interrupted prefix must be absent"
    assert len(set(destinations)) == 2, "each request owns its response"
    assert not any(path.exists() for path in destinations), "discard response files"
