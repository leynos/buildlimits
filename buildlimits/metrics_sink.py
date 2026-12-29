"""Transport port for validated native journal records.

Validation and emission share this protocol without coupling transport to the
vocabulary decoder. For example, a null sink accepts a bounded record and returns
True while a native journal adapter returns its delivery result.
"""

import typing as typ

from buildlimits.journal_priority import Priority

if typ.TYPE_CHECKING:
    import collections.abc as cabc


class MetricsSink(typ.Protocol):
    """Transport for a validated native journal record."""

    def emit(
        self, record: cabc.Mapping[str, str], /, *, priority: Priority = Priority.INFO
    ) -> bool:
        """Send one bounded record.

        Parameters
        ----------
        record : Mapping[str, str]
            ASCII native journal fields with a fixed vocabulary.
        priority : Priority
            The priority the emitter decided; the transport only writes it.

        Returns
        -------
        bool
            Whether the record reached its destination. A transport configured
            to discard records deliberately reports ``True``; one that wanted
            to send but could not reports ``False``, so a caller that must know
            what the operator saw can tell the two apart.
        """
