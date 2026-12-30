"""Generated contracts for the pure workspace-driver admission policy."""

from pathlib import PurePath

import rustc_query_support as queries
from hypothesis import example, given, settings
from hypothesis import strategies as st

from buildlimits.rustc_query_grammar import is_query
from buildlimits.rustc_query_workspace import (
    WrapperIdentity,
    is_normalized_query,
)

_DRIVER_PREFIXES = st.sampled_from((
    ("clippy-driver", "rustc"),
    ("dylint-driver", "rustc"),
    ("./clippy-driver", "rustc"),
    ("../tools/dylint-driver", "rustc"),
    ("/toolchain/clippy-driver", "rustc"),
    ("/toolchain/dylint-driver", "rustc"),
    ("clippy-driver.extra", "rustc"),
    ("/toolchain/dylint-driver.extra", "rustc"),
    ("other-wrapper", "rustc"),
))
_SUPPORTED_DRIVER_NAMES = frozenset({"clippy-driver", "dylint-driver"})
_IDENTITIES = st.sampled_from(tuple(WrapperIdentity))
_QUERY_ARGS = st.one_of(
    queries.SAFE_QUERY_STRATEGY,
    st.lists(st.sampled_from(queries.QUERY_RESTS), max_size=16),
)


@settings(max_examples=150, deadline=None)
@given(
    driver_prefix=_DRIVER_PREFIXES,
    rest=_QUERY_ARGS,
    policy_facts=st.tuples(_IDENTITIES, st.booleans(), st.booleans()),
)
@example(
    driver_prefix=("clippy-driver", "rustc"),
    rest=["-vV"],
    policy_facts=(WrapperIdentity.VERIFIED, True, False),
)
@example(
    driver_prefix=("clippy-driver", "rustc"),
    rest=["-vV"],
    policy_facts=(WrapperIdentity.NOT_CONFIGURED, True, False),
)
@example(
    driver_prefix=("clippy-driver", "rustc"),
    rest=["-vV"],
    policy_facts=(WrapperIdentity.UNVERIFIED, True, False),
)
@example(
    driver_prefix=("other-wrapper", "rustc"),
    rest=["-vV"],
    policy_facts=(WrapperIdentity.VERIFIED, True, False),
)
@example(
    driver_prefix=("dylint-driver", "rustc"),
    rest=["lib.rs"],
    policy_facts=(WrapperIdentity.VERIFIED, True, False),
)
@example(
    driver_prefix=("dylint-driver", "rustc"),
    rest=["--print=cfg"],
    policy_facts=(WrapperIdentity.VERIFIED, True, False),
)
@example(
    driver_prefix=("clippy-driver", "rustc"),
    rest=[],
    policy_facts=(WrapperIdentity.VERIFIED, True, False),
)
@example(
    driver_prefix=("dylint-driver", "rustc"),
    rest=["-vV"],
    policy_facts=(WrapperIdentity.VERIFIED, True, True),
)
@example(
    driver_prefix=("clippy-driver", "rustc"),
    rest=["-vV"],
    policy_facts=(WrapperIdentity.NOT_CONFIGURED, False, False),
)
def test_workspace_driver_requires_matching_identity_and_query_grammar(
    driver_prefix: tuple[str, str],
    rest: list[str],
    policy_facts: tuple[WrapperIdentity, bool, bool],
) -> None:
    """Driver admission requires a matching identity and complete query grammar."""
    identity, wrapper_configured, dylint_flags_present = policy_facts
    argv = (*driver_prefix, *rest)
    driver_name = PurePath(driver_prefix[0]).name
    expected_identity = (
        WrapperIdentity.VERIFIED
        if wrapper_configured
        else WrapperIdentity.NOT_CONFIGURED
    )
    expected = (
        driver_name in _SUPPORTED_DRIVER_NAMES
        and PurePath(driver_prefix[1]).name == "rustc"
        and identity is expected_identity
        and not (driver_name == "dylint-driver" and dylint_flags_present)
        and is_query(tuple(rest), has_driver=True)
    )

    assert (
        is_normalized_query(
            argv,
            identity,
            wrapper_configured=wrapper_configured,
            dylint_flags_present=dylint_flags_present,
        )
        is expected
    ), "driver admission follows only matching evidence and grammar"


@settings(max_examples=100, deadline=None)
@given(rest=queries.SAFE_QUERY_STRATEGY, driver_prefix=_DRIVER_PREFIXES)
@example(rest=["-vV"], driver_prefix=("clippy-driver", "rustc"))
@example(rest=["--print=cfg"], driver_prefix=("dylint-driver", "rustc"))
@example(rest=queries.cargo_probe(), driver_prefix=("clippy-driver", "rustc"))
def test_safe_queries_match_direct_rustc_on_common_driver_grammar(
    rest: list[str], driver_prefix: tuple[str, str]
) -> None:
    """Direct and driver forms agree when their grammar accepts the same argv."""
    direct_grammar = is_query(tuple(rest), has_driver=False)
    driver_grammar = is_query(tuple(rest), has_driver=True)
    assert direct_grammar and driver_grammar, "the shared strategy yields safe forms"

    direct = is_normalized_query(
        ("rustc", *rest),
        WrapperIdentity.UNVERIFIED,
        wrapper_configured=True,
        dylint_flags_present=False,
    )
    driver = is_normalized_query(
        (*driver_prefix, *rest),
        WrapperIdentity.VERIFIED,
        wrapper_configured=True,
        dylint_flags_present=False,
    )

    assert direct is direct_grammar, "direct rustc follows its unwrapped grammar"
    expected_driver = PurePath(driver_prefix[0]).name in _SUPPORTED_DRIVER_NAMES
    assert driver is expected_driver, "recognized drivers follow their grammar"
