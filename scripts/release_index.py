"""Poll PyPI's release index through explicit transport and time operations.

`IndexPolicy` carries the fetch, sleep, and clock functions, and `poll_index`
owns the bounded retry rule and PEP 691 decoding. `release_assets_cli` supplies
the curl adapter and uses the result when staging uploads and checking final
publication. The injected operations keep this policy independent of process
and clock access.
"""

import dataclasses as dc
import typing as typ

from scripts.release_assets import PypiFile, ReleaseAssetError
from scripts.release_metadata import parse_pep691_index

if typ.TYPE_CHECKING:
    import collections.abc as cabc


@dc.dataclass(frozen=True, slots=True)
class IndexPolicy:
    """The bounded external operations used while waiting for index visibility.

    Examples
    --------
    >>> policy = IndexPolicy(lambda _: (404, ""), lambda _: None, lambda: 0.0)
    >>> policy.attempts
    12
    """

    fetch: cabc.Callable[[str], tuple[int, str]]
    sleep: cabc.Callable[[float], None]
    clock: cabc.Callable[[], float]
    attempts: int = 12
    delay: float = 5
    report: cabc.Callable[[str], None] = lambda _line: None


def poll_index(
    url: str, expected: cabc.Collection[str], policy: IndexPolicy
) -> dict[str, PypiFile]:
    """Read inventories until every expected name appears or the budget expires.

    Returns
    -------
    dict[str, PypiFile]
        The final validated inventory.

    Raises
    ------
    ReleaseAssetError
        If a response is invalid or the visibility budget expires.

    Examples
    --------
    >>> policy = IndexPolicy(lambda _: (404, ""), lambda _: None, lambda: 0.0)
    >>> poll_index("https://pypi.org/simple/buildlimits/", (), policy)
    {}
    """
    started = policy.clock()
    expected_names = set(expected)
    index: dict[str, PypiFile] = {}
    for attempt in range(policy.attempts):
        status, body = policy.fetch(url)
        match status:
            case 404:
                index = {}
            case 200:
                index = parse_pep691_index(body, url)
            case _:
                msg = f"PyPI Simple index returned HTTP {status}"
                raise ReleaseAssetError(msg)
        if not expected_names or expected_names <= index.keys():
            return index
        if attempt + 1 < policy.attempts:
            policy.report(
                f"PyPI index HTTP {status}; retry {attempt + 1}/{policy.attempts}"
            )
            policy.report(f"Retry delay: {policy.delay}s")
            policy.sleep(policy.delay)
    absent = sorted(expected_names - index.keys())
    msg = (
        f"PyPI Simple index did not list expected release files: {absent}; "
        f"attempts={policy.attempts} elapsed_seconds={policy.clock() - started:.3f}"
    )
    raise ReleaseAssetError(msg)
