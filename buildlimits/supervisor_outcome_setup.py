"""Resource-free and construction boundaries for optional outcome recording.

:func:`build_shell` returns the shell and label source for the configured mode:
``NullOutcomeShell`` when recording is off, ``supervisor_outcomes.OutcomeShell``
when it records, or ``FailedOutcomeShell`` when that cannot be assembled. The
label source comes from ``supervisor_label_setup`` and is started by
:func:`start_labels`. The writer, reaper and statistics helper are created and
owned by ``supervisor_outcomes``; this module creates none of them. It also
holds the pure inputs that shell derives from supervisor state.
"""

import contextlib
import dataclasses as dc
import secrets
import typing as typ

from buildlimits import outcome_key, outcome_parser, outcome_shell_keys
from buildlimits.journal import log
from buildlimits.outcome_gate import QuietInputs
from buildlimits.outcome_record_encode import header_floor_bytes
from buildlimits.outcome_record_format import MAX_COMPACT_BYTES
from buildlimits.outcome_recorder_types import (
    LaunchPayload,
    Progress,
    Querying,
    RecorderState,
)
from buildlimits.outcome_retention import policy_from_settings
from buildlimits.outcome_retention_report import RetentionLimits
from buildlimits.outcome_sightings import request_metadata
from buildlimits.supervisor_label_setup import (
    LabelSetup,
    ranking_only,
    recording_labels,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from buildlimits.outcome_key import Salt
    from buildlimits.outcome_ports import (
        OutcomeStorePort,
    )
    from buildlimits.outcome_request_label import RequestEvidence
    from buildlimits.pending_request import Pending
    from buildlimits.request_labels import LabelSource
    from buildlimits.supervisor import Supervisor

OUTCOME_CLOSE_SECONDS = 1.0
_ORIGIN_PREFIXES: tuple[tuple[str, typ.Literal["registry", "git"]], ...] = (
    ("registry:", "registry"),
    ("git:", "git"),
)


def retention_document(
    supervisor: Supervisor, writer: OutcomeStorePort
) -> dict[str, object]:
    """Describe the effective policy and the writer's active snapshot.

    The limits are derived from the same validated settings the writer uses,
    so a status reader cannot see a different policy from the one the writer
    enforces. Closed history is reported by the archive command, which is the
    component that owns it.

    Returns
    -------
    dict[str, object]
        ``limits`` and ``active`` mappings, both JSON-compatible.
    """
    policy = policy_from_settings(
        supervisor.settings,
        header_floor=header_floor_bytes(),
        segment_limit=MAX_COMPACT_BYTES,
    )
    return {
        "limits": RetentionLimits.of(policy).as_dict(),
        "active": writer.retention().as_dict(),
    }


@dc.dataclass(frozen=True, slots=True)
class GroupEnding:
    """The cache-window facts captured before admission removes a group."""

    group_id: str
    is_cached: bool
    is_clean: bool
    evidence: RequestEvidence | None = None


def is_gate_due(progress: Progress, now: float, next_gate_at: float) -> bool:
    """Report whether a baseline exists and the next gate time arrived.

    Returns
    -------
    bool
        True only once the recorder has a baseline, no launch in the
        attribution window has ended yet, and the later of the two scheduled
        times has passed.
    """
    has_ended_launch = any(
        entry.runtime_seconds is not None for entry in progress.window.entries
    )
    if progress.baseline is not None and not has_ended_launch:
        return False
    return now >= max(progress.next_read_at, next_gate_at)


def mint_generation() -> str:
    """Return a fresh bounded supervisor generation token.

    The token is random rather than derived from the host, so it names one
    supervisor process without revealing a machine, path or process
    identifier. Sixteen random bytes keep collisions negligible across every
    restart that could share a store.

    Returns
    -------
    str
        Thirty-two lowercase hexadecimal characters.
    """
    return secrets.token_hex(16)


def launch_payload(entry: Pending, salt: Salt | None, generation: str) -> LaunchPayload:
    """Build the bounded metadata one cached launch retains.

    The payload names the salted request identity, its origin class, the argv
    parser's prediction and the supervisor generation that stamped the row. It
    never carries an argument, a path or a compiler output.

    Parameters
    ----------
    entry : Pending
        The admitted request.
    salt : Salt | None
        The local salt, or None until the writer has produced one.
    generation : str
        The supervisor generation the row will carry.

    Returns
    -------
    LaunchPayload
        The privacy-safe metadata for the launch.
    """
    argv = entry.request.argv
    env = entry.request.env
    return LaunchPayload(
        key=outcome_shell_keys.cache_key(argv, env, salt),
        origin=origin_kind(
            outcome_key.crate_origin(env, salt) if salt is not None else None
        ),
        parser_class=outcome_parser.parser_class(argv),
        metadata=request_metadata(argv),
        supervisor_generation=generation,
        is_request_labelled=entry.is_request_labelled,
    )


def disabled_description() -> dict[str, object]:
    """Return the fixed public status for any disabled recorder.

    Returns
    -------
    dict[str, object]
        A fresh disabled status mapping without exception details.
    """
    return {"enabled": False, "reason": "recorder_disabled"}


class NullOutcomeShell:
    """Resource-free implementation used whenever recording is off."""

    @staticmethod
    def launched(_entry: Pending, _group_id: str, /) -> None:
        """Ignore an admitted group without opening a recording resource."""

    @staticmethod
    def emptied(_ending: GroupEnding, /) -> None:
        """Ignore a group ending while outcome recording is disabled."""

    @staticmethod
    def on_tick(_now: float, /) -> None:
        """Keep the disabled shell inert on every supervisor tick."""

    @staticmethod
    def describe() -> dict[str, object] | None:
        """Omit the optional outcome section while recording is off.

        Returns
        -------
        None
            No status section is exposed while recording is disabled.
        """
        return None

    @staticmethod
    def retention() -> dict[str, object] | None:
        """Omit retention state while no outcome store exists.

        Returns
        -------
        None
            No retention section is exposed while recording is disabled.
        """
        return None

    @staticmethod
    def close(_timeout: float = OUTCOME_CLOSE_SECONDS, /) -> None:
        """Close no resources because the null shell owns none."""


class FailedOutcomeShell(NullOutcomeShell):
    """Expose an inert failed state when enabled startup cannot be assembled."""

    describe = staticmethod(disabled_description)


class OutcomeShellPort(typ.Protocol):
    """Loop-facing calls shared by active and null outcome shells."""

    def launched(self, entry: Pending, group_id: str, /) -> None:
        """Observe a successfully released cached launch."""

    def emptied(self, ending: GroupEnding, /) -> None:
        """Observe a cached group after admission accounts for its ending."""

    def on_tick(self, now: float, /) -> None:
        """Poll bounded recorder work once from the event loop."""

    def describe(self) -> dict[str, object] | None:
        """Return an optional status section."""

    def retention(self) -> dict[str, object] | None:
        """Return the effective retention limits and active history."""

    def close(self, timeout: float = OUTCOME_CLOSE_SECONDS, /) -> None:
        """Release all optional resources within the supplied bound."""


class OutcomeWiring(typ.NamedTuple):
    """What the supervisor installs once outcome recording is configured.

    The caller assigns both members, so every effect on the supervisor is
    visible where :func:`build_shell` is called.
    """

    shell: OutcomeShellPort
    labels: LabelSource


def build_shell(
    supervisor: Supervisor,
    setup: LabelSetup | None,
    warn: cabc.Callable[[str], None],
) -> OutcomeWiring:
    """Create resource-owning collaborators only for explicit record mode.

    Nothing here touches the marker directory: the label source it returns is
    not yet started, and the caller starts it with :func:`start_labels`.

    Parameters
    ----------
    supervisor : Supervisor
        Supplies the settings and the ports the shell reads.
    setup : LabelSetup | None
        Label and ranking inputs, or ``None`` when the cache is not labelled.
    warn : Callable[[str], None]
        Takes the recorder's shutdown warnings.

    Returns
    -------
    OutcomeWiring
        The active, null or fail-closed shell for the configured mode, and the
        label source its groups must use, not yet started; ``NO_LABELS`` unless
        requests are labelled or ranked.
    """
    if supervisor.settings.cache_outcomes != "record":
        return OutcomeWiring(NullOutcomeShell(), ranking_only(setup))
    try:
        from buildlimits.supervisor_outcomes import OutcomeDependencies as ShellPorts
        from buildlimits.supervisor_outcomes import OutcomeShell

        labels = recording_labels(setup)
        ports = ShellPorts(labels=labels, warn=warn, policy=supervisor.summaries.policy)
        shell = OutcomeShell(supervisor, dependencies=ports)
        return OutcomeWiring(shell, labels)
    except Exception:  # ruff: ignore[catch-exception-or-base-exception] - recorder construction must not block supervisor startup.
        with contextlib.suppress(Exception):
            log("cache outcome recorder disabled during initialization")
        with contextlib.suppress(Exception):
            supervisor.metrics.emit(
                "outcome_reading",
                outcome_reason="recorder_disabled",
                readings_failed=1,
            )
        return OutcomeWiring(FailedOutcomeShell(), ranking_only(setup))


def start_labels(
    labels: LabelSource,
    setup: LabelSetup | None,
) -> LabelSource:
    """Prepare markers and return the source that survived startup.

    Parameters
    ----------
    labels : LabelSource
        The unstarted source.
    setup : LabelSetup | None
        Inputs for the replacement source and its warning.

    Returns
    -------
    LabelSource
        The started source, or ranking-only fallback after marker failure.
    """
    try:
        labels.start()
    except OSError as error:
        sink = setup.warning_sink if setup is not None else None
        if sink is not None:
            with contextlib.suppress(OSError):
                sink(
                    f"request labels disabled: {type(error).__name__} preparing markers"
                )
        return ranking_only(setup, getattr(labels, "fallback_counter", None))
    return labels


def exists_or_unknown(path: Path) -> bool:
    """Treat a barrier inspection error as present, preserving the safe gate.

    Returns
    -------
    bool
        Whether the marker exists or could not be inspected safely.
    """
    try:
        path.stat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def quiet_inputs(
    supervisor: Supervisor, state: RecorderState, now: float
) -> QuietInputs:
    """Sample every quiet-gate clause without changing admission state.

    Parameters
    ----------
    supervisor : Supervisor
        The running supervisor whose read-only state supplies the clauses.
    state : RecorderState
        The recorder state, read only to report a query already in flight.
    now : float
        Monotonic time used to describe recovery.

    Returns
    -------
    QuietInputs
        The current values used by the independent quiet-point gate.
    """
    recovery = supervisor.recovery.describe(now)
    return QuietInputs(
        counts=supervisor.admission.counts(),
        is_reachable=supervisor.admission.cached,
        is_cache_allowed=supervisor.server.cache_allowed(),
        is_recovery_idle=recovery["phase"] == "idle",
        has_barrier=exists_or_unknown(supervisor.settings.recovery_marker),
        has_query_in_flight=isinstance(state, Querying),
    )


def origin_kind(value: str | None) -> typ.Literal["registry", "git", "path", "unknown"]:
    """Reduce a private origin label to the closed persisted origin class.

    Returns
    -------
    Literal[registry, git, path, unknown]
        The fixed, privacy-safe origin category.
    """
    if value is None:
        return "unknown"
    for prefix, kind in _ORIGIN_PREFIXES:
        if value.startswith(prefix):
            return kind
    return "path"
