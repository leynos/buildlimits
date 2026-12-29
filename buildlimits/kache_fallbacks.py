"""Fallback counter policy for unusable kache request evidence."""

import typing as typ

from buildlimits.request_fallbacks import FallbackCounter

if typ.TYPE_CHECKING:
    import collections.abc as cabc


class FallbackPolicy(FallbackCounter):
    """Count each closed fallback reason at request admission."""

    @staticmethod
    def runtime_overridden(env: cabc.Mapping[str, str]) -> bool:
        """Say whether the request writes outside the configured event store.

        Returns
        -------
        bool
            True when an explicit runtime directory makes attribution unsafe.
        """
        return "KACHE_RUNTIME_DIR" in env
