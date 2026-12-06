"""Caller shapes shared by the in-scope cache composition tests.

kache and Trucker compose the same caller shapes with their own client: a
plain compiler, the Clippy and Dylint workspace wrappers Cargo installs ahead
of it, and a caller that had already wrapped the compiler in any supported
cache. Sharing the table keeps the two backends' coverage aligned; each test
still supplies its own managed client, environment and group registry.
"""

import typing as typ

import pytest
from request_helpers import launch_pending

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.groups import Groups


def composition_mark(managed: str) -> pytest.MarkDecorator:
    """Return the parametrization marker for one backend's caller shapes.

    Returns
    -------
    pytest.MarkDecorator
        The ``requested``/``expected`` parameter rows.
    """
    rows = compositions(managed)
    return pytest.mark.parametrize(
        ("requested", "expected"),
        [(requested, expected) for _, requested, expected in rows],
        ids=[case for case, _, _ in rows],
    )


def assert_composed(
    groups: Groups,
    requested: tuple[str, ...],
    expected: tuple[str, ...],
    env: cabc.Mapping[str, str],
) -> None:
    """Require one caller shape to compose with exactly one managed client.

    Raises
    ------
    AssertionError
        If the composed vector is not the expected one.
    """
    spec = groups.launch_spec(launch_pending(requested, env), cached=True)
    if spec.argv != expected:
        message = "one managed client wraps the bare compiler"
        raise AssertionError(message)


def compositions(
    managed: str,
) -> tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...]:
    """Return the caller shapes every in-scope backend must compose.

    Parameters
    ----------
    managed : str
        The configured client the group must run.

    Returns
    -------
    tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...]
        One ``(case id, requested argv, composed argv)`` row per shape.
    """
    plain = ("/t/rustc", "-vV")
    return (
        ("plain", plain, (managed, *plain)),
        (
            "clippy-wrapper",
            ("/t/clippy-driver", *plain),
            (managed, "/t/clippy-driver", *plain),
        ),
        (
            "dylint-wrapper",
            ("/t/dylint-driver", *plain),
            (managed, "/t/dylint-driver", *plain),
        ),
        (
            "callers-trucker-layer",
            ("/caller/trucker", *plain),
            (managed, *plain),
        ),
        (
            "callers-kache-layer",
            ("/caller/kache", *plain),
            (managed, *plain),
        ),
        (
            "callers-sccache-layer",
            ("/caller/sccache", *plain),
            (managed, *plain),
        ),
    )
