"""Check transport safety and malformed-index refusal at explicit read seams."""

import pytest

from scripts.release_assets import ReleaseAssetError
from scripts.release_curl import (
    PYPI_DOWNLOAD_CURL_ARGUMENTS,
    SIMPLE_INDEX_CURL_ARGUMENTS,
)
from scripts.release_index import IndexPolicy, poll_index
from scripts.release_queries import read_inventory


@pytest.mark.parametrize(
    "arguments", [SIMPLE_INDEX_CURL_ARGUMENTS, PYPI_DOWNLOAD_CURL_ARGUMENTS]
)
def test_release_transport_is_https_only_and_bounded(
    arguments: tuple[str, ...],
) -> None:
    """Both transfers treat URLs literally and bound connects, retries and attempts."""
    for flag in ("--proto", "--proto-redir"):
        assert arguments[arguments.index(flag) + 1] == "=https", (
            f"{flag} must restrict transfers to HTTPS"
        )
    assert "--globoff" in arguments, "disable URL expansion"
    for flag in (
        "--retry",
        "--retry-delay",
        "--retry-max-time",
        "--connect-timeout",
        "--max-time",
    ):
        assert int(arguments[arguments.index(flag) + 1]) > 0, (
            f"{flag} must impose a positive bound"
        )
    assert ("--fail" in arguments) == (arguments is PYPI_DOWNLOAD_CURL_ARGUMENTS), (
        "Simple-index 404 is a pending publisher, distribution downloads must succeed"
    )


def test_index_rejects_malformed_success_without_retry() -> None:
    """A 200 response with invalid JSON cannot become an empty successful inventory."""
    sleeps: list[float] = []
    policy = IndexPolicy(
        lambda url: read_inventory(url, lambda _: (200, "not-json")),
        sleeps.append,
        lambda: 0.0,
    )
    with pytest.raises(ReleaseAssetError):
        poll_index("https://pypi.org/simple/example/", ("example.whl",), policy)
    assert not sleeps, "invalid metadata fails immediately"
