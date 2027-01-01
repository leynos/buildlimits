"""Each composer fallback carries the reason that diagnostic delivery records."""

import typing as typ
from pathlib import Path

import pytest
from concrete_rustc import concrete_rustc

from buildlimits import request_composer
from buildlimits.compiler_resolution import RESOLUTION_FAILURES, UNRESOLVED_VARIABLE
from buildlimits.compiler_shim import ShimError
from buildlimits.rank_refusal_reporter import RefusalReporter
from buildlimits.ranking_policy import Ranking
from buildlimits.request_composer import Unlabelled
from buildlimits.request_labels import RankingOnly

if typ.TYPE_CHECKING:
    from buildlimits.compiler_shim import ShimFailure


@pytest.mark.parametrize(
    "reason",
    [
        *sorted(RESOLUTION_FAILURES),
        "compiler_unsupported",
        "compiler_unresolved",
        "compiler_lookup_failed",
        "shim_install_failed",
        "shim_not_concrete",
        "shim_is_proxy",
        "shim_untrusted",
    ],
)
def test_fallback_reason_is_carried_and_delivered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    """The result, tally and emitted metric agree on the decision's reason."""
    records: list[tuple[str, dict[str, object]]] = []

    def record(event: str, **fields: object) -> None:
        """Capture the structured delivery boundary."""
        records.append((event, fields))

    reporter = RefusalReporter(650, None, lambda _message: None, record)
    labels = RankingOnly(tmp_path, ranking=Ranking(650, tmp_path / "report", reporter))
    compiler = concrete_rustc(tmp_path)
    argv = (str(compiler),)
    env: dict[str, str] = {}
    if reason in RESOLUTION_FAILURES:
        env[UNRESOLVED_VARIABLE] = reason
    elif reason == "compiler_unsupported":
        argv = ("clippy-driver",)
    elif reason == "compiler_unresolved":
        argv = (str(tmp_path / "missing" / "rustc"),)
    elif reason == "compiler_lookup_failed":

        def deny(*_args: object) -> None:
            """Raise at the lookup boundary, before installation."""
            raise PermissionError("private path")

        monkeypatch.setattr(request_composer, "locate", deny)
    else:

        def refuse(_root: Path, _compiler: str) -> Path:
            """Raise an installation decision with a closed reason."""
            raise ShimError("private path", typ.cast("ShimFailure", reason))

        monkeypatch.setattr(request_composer, "install_shim", refuse)
    launch = labels.prepare_and_compose(argv, env, "g1", "/")
    assert isinstance(launch, Unlabelled), "fallback is unwrapped"
    assert launch.reason == reason, "the launch explicitly carries its fallback"
    assert dict(labels.fallbacks) == {reason: 1}, "the original tally is preserved"
    assert records == [
        ("shim_rank_fallback", {"shim_rank_reason": reason, "shim_rank_fallbacks": 1})
    ], "delivery reads the decision without inferring it from counter changes"
