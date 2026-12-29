"""Shared closed reasons for compiler resolution and its observations.

The resolver produces these values. Request decoding and metric validation use
the same set so that adding a reason updates every boundary together.
"""

import typing as typ

type ResolutionFailure = typ.Literal[
    "no_compiler",
    "toolchain_argument",
    "proxy_unanswered",
    "proxy_answer_unusable",
    "proxy_check_failed",
]
"""Why no concrete compiler could be named: nothing to run, an explicit
``+toolchain``, a proxy that did not answer, an answer that is not a usable
non-proxy compiler, or a compiler the file system could not be asked about."""

RESOLUTION_FAILURES: frozenset[ResolutionFailure] = frozenset({
    "no_compiler",
    "toolchain_argument",
    "proxy_unanswered",
    "proxy_answer_unusable",
    "proxy_check_failed",
})
