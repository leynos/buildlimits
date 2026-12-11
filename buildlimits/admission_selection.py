"""Choose which waiting request takes the next token: bounded bypass.

The queue is first-in, first-out unless some waiting requests are *preferred*
(a gating compile today; a timed build or a predicted cache hit in the
designs that share this rule). The oldest preferred request may then be
admitted ahead of older requests, but only while none of the requests it would
skip has already been skipped ``max_bypass`` times. Each skip increments the
skipped request's bypass count.

Why a count and not an age: the admission core is pure and has no clock, a
count is exact, and it gives a bound a model checker can state. A request is
bypassed at most ``max_bypass`` times, and once it has been, nothing can
overtake it again, so it is admitted after the requests ahead of it plus at
most ``max_bypass`` more (ADR 014, RFC 0002 invariant Q3). With
``max_bypass`` of zero the rule is first-in, first-out.

Selection changes only *which* request takes a token. Token accounting, cache
composition and cancellation stay in :mod:`buildlimits.admission`.
"""

import dataclasses as dc
import itertools
import typing as typ

if typ.TYPE_CHECKING:
    import collections
    import collections.abc as cabc

    from buildlimits.effects import RequestId

__all__ = ["Priority", "choose"]


def choose(
    queue: cabc.Sequence[RequestId],
    preferred: cabc.Set[RequestId],
    bypass: cabc.Mapping[RequestId, int],
    max_bypass: int,
) -> int:
    """Return the queue index of the request that takes the next token.

    Parameters
    ----------
    queue : Sequence[RequestId]
        Waiting requests, oldest first.
    preferred : Set[RequestId]
        The waiting requests marked preferred.
    bypass : Mapping[RequestId, int]
        How many times each waiting request has been bypassed; a request with
        no entry has been bypassed never.
    max_bypass : int
        The most times any request may be bypassed. Zero disables promotion.

    Returns
    -------
    int
        The index of the oldest preferred request when it is behind at least
        one request and every request ahead of it still has a bypass left;
        otherwise zero, the head.

    Examples
    --------
    >>> choose([1, 2, 3], {3}, {}, 2)
    2
    >>> choose([1, 2, 3], {3}, {2: 2}, 2)
    0
    >>> choose([1, 2, 3], {3}, {}, 0)
    0
    """
    index = next((i for i, rid in enumerate(queue) if rid in preferred), 0)
    skipped = itertools.islice(queue, index)
    if all(bypass.get(rid, 0) < max_bypass for rid in skipped):
        return index
    return 0


@dc.dataclass(slots=True)
class Priority:
    """The waiting requests' priority state, owned by one admission core.

    Attributes
    ----------
    max_bypass : int
        The most times any request may be bypassed; zero (the default) keeps
        the queue first-in, first-out.
    preferred : set[RequestId]
        The waiting requests marked preferred.
    bypass : dict[RequestId, int]
        How many times each waiting request has been bypassed.
    """

    max_bypass: int = 0
    preferred: set[RequestId] = dc.field(default_factory=set)
    bypass: dict[RequestId, int] = dc.field(default_factory=dict)

    def mark(self, request_id: RequestId, *, preferred: bool) -> None:
        """Record whether a newly queued request is preferred."""
        if preferred:
            self.preferred.add(request_id)

    def take(self, queue: collections.deque[RequestId]) -> RequestId:
        """Remove and return the chosen request, charging a bypass to each skipped.

        Parameters
        ----------
        queue : deque[RequestId]
            Waiting requests, oldest first; must not be empty.

        Returns
        -------
        RequestId
            The request that takes the token.

        Examples
        --------
        >>> import collections
        >>> priority = Priority(max_bypass=2, preferred={3})
        >>> waiting = collections.deque([1, 2, 3])
        >>> priority.take(waiting), list(waiting), priority.bypass
        (3, [1, 2], {1: 1, 2: 1})
        """
        index = choose(queue, self.preferred, self.bypass, self.max_bypass)
        for skipped in itertools.islice(queue, index):
            self.bypass[skipped] = self.bypass.get(skipped, 0) + 1
        request_id = queue[index]
        del queue[index]
        self.forget(request_id)
        return request_id

    def forget(self, request_id: RequestId) -> None:
        """Drop one request's priority state, whether or not it has any."""
        self.preferred.discard(request_id)
        self.bypass.pop(request_id, None)

    def clear(self) -> None:
        """Drop every request's priority state."""
        self.preferred.clear()
        self.bypass.clear()
