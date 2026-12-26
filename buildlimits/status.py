"""The status document that the supervisor reports about itself.

Guildmaster reports no free, held or waiting counts, and probing its pool by
reading it would take a token. The status therefore comes from the
supervisor's own state: capacity, held tokens, waiting requests, running and
draining groups, and whether new groups are being cached. :func:`describe`
builds that document inside the supervisor. :mod:`buildlimits.status_client`
fetches it, :mod:`buildlimits.status_render` presents it, and
:mod:`buildlimits.status_cli` is the operator command.
"""

import resource
import typing as typ

    server = supervisor.server
    reading = supervisor.recovery.view
    recovery = recovery_outlook.RecoverySnapshot(
        now, reading.transaction.state, reading.outlook(now)
    )
