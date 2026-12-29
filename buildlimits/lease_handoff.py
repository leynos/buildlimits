"""Represent validated hold-only rights for the adapter and custody policy.

LeaseHandoff carries descriptor identities after the offer boundary validates
syntax and kernel roles. Adapter preflight owns inheritance flag changes;
placement uses the separate custody transport before releasing the child.
"""

import dataclasses as dc


@dc.dataclass(frozen=True, slots=True)
class LeaseHandoff:
    """Validated hold-only rights, before inheritance flags are changed."""

    locks: tuple[int, ...]
    control: int
