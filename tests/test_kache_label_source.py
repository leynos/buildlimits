"""Which label source each cache mode gets when recording is on."""

from pathlib import Path

import pytest

from buildlimits.config import SupervisorConfig
from buildlimits.kache_labels import KacheLabels
from buildlimits.label_sources import label_source
from buildlimits.request_labels import NO_LABELS, LabelSource, RequestLabels


def _source(root: Path, mode: str, cache_dir: Path | None = None) -> LabelSource:
    """Choose the source for one configuration, under a private runtime root."""
    config = SupervisorConfig(
        socket_path=root / "supervisor.sock",
        cache_mode=mode,
        kache_socket=Path("/run/kache.sock") if mode == "kache" else None,
        kache_cache_dir=cache_dir,
    )
    return label_source(config, 42)


def test_sccache_requests_are_labelled_through_the_shim(tmp_path: Path) -> None:
    """The sccache mode keeps its per-request shim."""
    assert isinstance(_source(tmp_path, "sccache"), RequestLabels), (
        "The sccache mode keeps its per-request shim"
    )


def test_kache_requests_are_labelled_from_the_store_event_log(tmp_path: Path) -> None:
    """A kache store names its own log; no shim is involved."""
    source = _source(tmp_path, "kache", Path("/var/cache/kache"))
    assert isinstance(source, KacheLabels), (
        "A kache store names its own log; no shim is involved"
    )


def test_kache_without_a_named_store_has_no_log_to_read(tmp_path: Path) -> None:
    """Without KACHE_CACHE_DIR the default store is not ours to guess."""
    source = _source(tmp_path, "kache")
    assert source is NO_LABELS, (
        "Without KACHE_CACHE_DIR the default store is not ours to guess"
    )


@pytest.mark.parametrize("mode", ["direct"])
def test_other_modes_keep_the_counter_window(tmp_path: Path, mode: str) -> None:
    """A mode with no per-request evidence labels nothing."""
    assert _source(tmp_path, mode) is NO_LABELS, (
        "A mode with no per-request evidence labels nothing"
    )
