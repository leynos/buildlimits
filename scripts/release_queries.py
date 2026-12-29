"""Translate release discovery into GitHub and PyPI client operations.

The CLI supplies a command runner and retry timing. These adapters own HTTP
status decoding, temporary response files and GitHub JSON. The index policy
receives validated inventories and decides only when expected files appear.
Draft queries return typed presence. release_draft composes retries and writes.
"""

import enum
import json
import tempfile
import typing as typ
from http import HTTPStatus
from pathlib import Path

from scripts.release_assets import PypiFile, ReleaseAssetError
from scripts.release_commands import require_success
from scripts.release_curl import SIMPLE_INDEX_CURL_ARGUMENTS
from scripts.release_metadata import parse_github_asset_digests, parse_pep691_index

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from scripts.release_commands import Result

_SIMPLE_ACCEPT = "application/vnd.pypi.simple.v1+json"


def fetch_index_once(
    url: str, runner: cabc.Callable[[list[str]], Result]
) -> tuple[int, str]:
    """Fetch an index, for example HTTP 404 returns (404, "").

    Return the HTTP status and the PEP 691 body for a successful lookup.

    Returns
    -------
    tuple[int, str]

    Raises
    ------
    ReleaseAssetError
        If the input violates the release contract.
    """
    # Curl can truncate a partial response on retry only with seekable output.
    with tempfile.TemporaryDirectory() as directory:
        response = Path(directory) / "index.json"
        result = runner([
            *SIMPLE_INDEX_CURL_ARGUMENTS,
            "--header",
            f"Accept: {_SIMPLE_ACCEPT}",
            "--output",
            str(response),
            url,
        ])
        require_success(result, "curl Simple index request")
        try:
            status = int(result.stdout)
        except ValueError as error:
            msg = "curl did not report an HTTP status for the Simple index"
            raise ReleaseAssetError(msg) from error
        body = response.read_text(encoding="utf-8") if status == HTTPStatus.OK else ""
    return status, body


class DraftState(enum.Enum):
    """Typed lookup outcome, e.g. ABSENT permits draft creation."""

    FOUND = "found"
    ABSENT = "absent"


def lookup_draft(tag: str, runner: cabc.Callable[[list[str]], Result]) -> DraftState:
    """Read presence, e.g. HTTP 404 returns DraftState.ABSENT.

    Returns
    -------
    DraftState
        Presence after one read.
    """
    view = runner(["gh", "release", "view", tag, "--json", "tagName"])
    if view.returncode == 0:
        return DraftState.FOUND
    diagnostic = f"{view.stdout}\n{view.stderr}".casefold()
    if "not found" not in diagnostic and "404" not in diagnostic:
        require_success(view, "gh release view")
    return DraftState.ABSENT


def release_assets(
    tag: str, runner: cabc.Callable[[list[str]], Result]
) -> tuple[dict[str, str | None], bool]:
    """Read digests and draft state, e.g. an empty draft returns ({}, True).

    Returns
    -------
    tuple[dict[str, str | None], bool]

    """
    result = runner(["gh", "release", "view", tag, "--json", "assets,isDraft"])
    require_success(result, "gh release view")
    return parse_github_asset_digests(result.stdout), json.loads(result.stdout).get(
        "isDraft"
    ) is True


def read_inventory(
    url: str, fetch: cabc.Callable[[str], tuple[int, str]]
) -> dict[str, PypiFile]:
    """Decode an index response, for example a missing project returns {}.

    Returns
    -------
    dict[str, PypiFile]
        Validated inventory for a successful response.

    Raises
    ------
    ReleaseAssetError
        If the index returns an unexpected status or malformed metadata.
    """
    status, body = fetch(url)
    if status == HTTPStatus.NOT_FOUND:
        return {}
    if status == HTTPStatus.OK:
        return parse_pep691_index(body, url)
    msg = f"PyPI Simple index returned HTTP {status}"
    raise ReleaseAssetError(msg)
