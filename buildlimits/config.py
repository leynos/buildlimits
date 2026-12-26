"""Supervisor configuration and the runtime paths the adapters share.

The role writes optional settings to ``~/.config/buildlimits/supervisor.toml``.
Adapters read only ``BUILD_LIMITS_SOCKET`` and ``BUILD_LIMITS_HEARTBEAT_SECS``.
Sockets live under ``$XDG_RUNTIME_DIR`` to fit the Unix path limit.
"""

import dataclasses as dc
import tomllib
import typing as typ
from pathlib import Path

from buildlimits import (
    cache_modes,
    config_mode_keys,
    config_priority,
    config_retention,
    config_values,
    oom_rank,
)
from buildlimits.outcome_retention import (
    DEFAULT_HEADROOM_BYTES,
    DEFAULT_MAX_AGE_DAYS,
    LEGACY_MAX_BYTES,
)
from buildlimits.runtime_paths import runtime_dir as runtime_dir
from buildlimits.runtime_paths import supervisor_socket as supervisor_socket

if typ.TYPE_CHECKING:
    import collections.abc as cabc

# Keep direct first and derive cache modes from the backend registry so
# validation cannot accept a mode that has no backend.
CACHE_MODES: tuple[str, ...] = (
    "direct",
    *(mode for mode in cache_modes.MODES if mode != "direct"),
)
CACHE_RECOVERY_POLICIES = ("manual", "starved")
CACHE_OUTCOMES = ("off", "record")
_CACHE_MODE_ERROR = f"cache_mode must be one of {', '.join(CACHE_MODES)}"

# Environment-based resolution could start a second daemon inside the build
# scope. Pin the socket so every group uses the daemon the supervisor probed.
_KACHE_SOCKET_ERROR = "kache_socket must be set when cache_mode is 'kache'"


class ConfigError(Exception):
    """The supervisor configuration is invalid."""


@dc.dataclass(frozen=True, slots=True)
class SupervisorConfig:
    """The supervisor's settings.

    Attributes
    ----------
    pool_backend : str
        Local per-supervisor budget or shared Guildmaster device.
    device : Path
        The token device.
    slots : int
        The pool's configured capacity, reported by status.
    socket_path : Path
        Where the supervisor listens.
    lock_path : Path
        The singleton lock.
    compilers_slice : str
        The slice unit that holds every compiler scope.
    cancel_grace_seconds : float
        Seconds between ``SIGTERM`` and ``SIGKILL`` for a terminated group.
    drain_timeout_seconds : float
        The longest start-up waits for surviving groups to drain.
    cache_mode : str
        ``sccache`` to compose admitted compilers with the managed server,
        ``kache`` to compose them with an unowned kache daemon, or ``direct``
        to run them without a cache.
    sccache_executable : str
        The sccache client, when ``cache_mode`` is ``sccache``.
    sccache_unit : str
        The managed server's user unit.
    sccache_socket : Path
        The managed server's socket.
    cache_recovery : str
        ``manual`` to recover the managed server only when an operator asks,
        or ``starved`` to also recover it when a waiting request cannot
        progress because the server retains detached work. It is accepted and
        inert in every mode but ``sccache``.
    cache_outcomes : str
        ``off`` to leave outcome recording disabled, or ``record`` to enable
        it when the build supports the recording integration.
    cache_outcomes_max_age_days : int
        Oldest retained outcome age in days; zero disables age eviction.
    cache_outcomes_max_bytes : int
        Logical uncompressed bytes retained across active, sealed and archived
        history; zero disables the byte bound and requires segmentation.
    cache_outcomes_max_records : int
        Explicit retained-record cap; zero leaves the segmented policy
        uncapped and keeps the legacy 10,000-row cap in legacy mode.
    cache_outcomes_archive_headroom_bytes : int
        Temporary disk space an archive run may use; it never counts against
        the retained byte budget.
    cache_outcomes_archive_preset : int
        XZ compression preset from 0 (fastest) to 9 (smallest).
    admission_priority : str
        ``off`` for first-in, first-out admission, or ``gating`` to let
        proc-macro and build-script compiles overtake ordinary ones (ADR 017).
    priority_max_bypass : int
        How many times a request may be overtaken before it is protected;
        inert while ``admission_priority`` is ``off``.
    recovery_marker : Path
        The restart barrier. The managed service refuses to start while this
        path exists, so recovery cannot leave the cache running with its
        detached work unaccounted.
    kache_executable : str
        The kache client, when ``cache_mode`` is ``kache``.
    kache_socket : Path or None
        The separately managed kache daemon's socket, exported to every
        admitted group as ``KACHE_SOCKET_PATH``. Validation requires it when
        ``cache_mode`` is ``kache``; ``None`` is valid only in the other
        modes, where the key is inert.
    compiler_oom_score_adj : int
        The ``oom_score_adj`` each admitted compile is raised to, so the
        kernel's OOM killer prefers it to the supervisor and the cache server.
        A score at or below the supervisor's own changes nothing, because a
        score is only ever raised.
    kache_cache_dir : Path or None
        The kache store health checks, exported to every admitted group as
        ``KACHE_CACHE_DIR``. ``None`` leaves the check to kache's own
        resolution, under ``$XDG_CACHE_HOME/kache`` or ``~/.cache/kache``.
        Health cannot check a path the supervisor was never told, so a host
        that moves the store should name it here.
    """

    device: Path = Path("/dev/guild")
    slots: int = 2
    socket_path: Path = dc.field(default_factory=supervisor_socket)
    lock_path: Path = dc.field(
        default_factory=lambda: runtime_dir() / "supervisor.lock"
    )
    compilers_slice: str = "buildlimits-compilers.slice"
    cancel_grace_seconds: float = 10.0
    drain_timeout_seconds: float = 120.0
    cache_mode: str = "sccache"
    sccache_executable: str = "sccache"
    sccache_unit: str = "buildlimits-sccache.service"
    sccache_socket: Path = dc.field(
        default_factory=lambda: runtime_dir() / "sccache.sock"
    )
    cache_recovery: str = "starved"
    cache_outcomes: str = "off"
    cache_outcomes_max_age_days: int = DEFAULT_MAX_AGE_DAYS
    cache_outcomes_max_bytes: int = LEGACY_MAX_BYTES
    cache_outcomes_max_records: int = 0
    cache_outcomes_archive_headroom_bytes: int = DEFAULT_HEADROOM_BYTES
    cache_outcomes_archive_preset: int = 6
    admission_priority: str = "off"
    priority_max_bypass: int = config_priority.DEFAULT_MAX_BYPASS
    recovery_marker: Path = dc.field(
        default_factory=lambda: runtime_dir() / "cache-recovery"
    )
    kache_executable: str = "kache"
    # Required only in kache mode. See _KACHE_SOCKET_ERROR.
    kache_socket: Path | None = None
    # None means "kache's own store"; health cannot check it, so a host that
    # moves the store between filesystems must name it here.
    kache_cache_dir: Path | None = None
    compiler_oom_score_adj: int = oom_rank.DEFAULT_SCORE
    pool_backend: str = "local"


def load(
    path: Path | None, *, header_floor: int | None = None, required: bool = False
) -> SupervisorConfig:
    """Load the supervisor configuration.

    Parameters
    ----------
    path : Path | None
        The TOML file, or ``None`` for defaults only. A missing file also
        yields the defaults unless required.
    header_floor : int | None
        The encoder's smallest replacement header, or None to omit its rule.
    required : bool
        Require a named file to be readable.

    Returns
    -------
    SupervisorConfig
        The validated configuration. Invalid files raise ``ConfigError``.

    Examples
    --------
    >>> load(None).cache_mode
    'sccache'
    """
    return load_with_source(path, header_floor=header_floor, required=required)[0]


def load_with_source(
    path: Path | None, *, header_floor: int | None = None, required: bool = False
) -> tuple[SupervisorConfig, Path | None]:
    """Load settings and identify the file actually used for this launch.

    Parameters
    ----------
    path : Path | None
        Optional supervisor TOML file.
    header_floor : int | None
        Minimum replacement header required by the encoder.
    required : bool
        Require a named file to be readable.

    Returns
    -------
    tuple[SupervisorConfig, Path | None]
        Validated settings and the source path, or ``None`` for defaults.

    Raises
    ------
    ConfigError
        If reading, parsing or validation fails.

    Examples
    --------
    >>> load_with_source(None)[1] is None
    True
    """
    if path is not None:
        try:
            raw = tomllib.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as error:
            if required:
                msg = f"cannot read {path}: {error}"
                raise ConfigError(msg) from error
        except (OSError, tomllib.TOMLDecodeError) as error:
            msg = f"cannot read {path}: {error}"
            raise ConfigError(msg) from error
        else:
            return validate(from_mapping(raw), header_floor=header_floor), path
    return validate(SupervisorConfig(), header_floor=header_floor), None


def from_mapping(raw: cabc.Mapping[str, object]) -> SupervisorConfig:
    """Build a configuration from parsed TOML.

    This boundary checks explicit keys, types and mutually exclusive fields.
    It applies the legacy-file backend default before constructing settings.
    ``validate`` then checks ranges on the resulting settings, regardless of
    whether their source was TOML, CLI options or direct construction.
    Fileless ``load(None)`` instead preserves the local dataclass default.

    Returns
    -------
    SupervisorConfig
        The configuration, not yet validated.

    Raises
    ------
    ConfigError
        If a key is unknown or has the wrong type.
    """
    values = _typed_settings(raw)
    # Legacy TOML installations share their budget across supervisors.
    values.setdefault("pool_backend", "guildmaster")
    if values["pool_backend"] == "local" and "device" in values:
        msg = "device requires pool_backend guildmaster"
        raise ConfigError(msg)
    mode_error = config_mode_keys.foreign_key_error(values)
    if mode_error is not None:
        raise ConfigError(mode_error)
    # Each supplied value has been converted to its field's declared type.
    return SupervisorConfig(**typ.cast("dict[str, typ.Any]", values))


def _typed_settings(raw: cabc.Mapping[str, object]) -> dict[str, object]:
    """Convert explicit TOML settings before applying cross-field rules.

    Returns
    -------
    dict[str, object]
        Converted explicit settings.

    Raises
    ------
    ConfigError
        A key is unknown or has the wrong type.

    Examples
    --------
    >>> _typed_settings({"slots": 2})
    {'slots': 2}
    """
    fields = {field.name: field for field in dc.fields(SupervisorConfig)}
    values: dict[str, object] = {}
    for key, value in raw.items():
        if key not in fields:
            msg = f"unknown setting {key!r}"
            raise ConfigError(msg)
        converted = config_values.coerce(fields[key].type, value)
        if converted is None:
            msg = f"setting {key!r} has the wrong type"
            raise ConfigError(msg)
        values[key] = converted
    return values


def validate(
    config: SupervisorConfig, *, header_floor: int | None = None
) -> SupervisorConfig:
    """Check value ranges.

    Returns
    -------
    SupervisorConfig
        The same configuration.

    Raises
    ------
    ConfigError
        If a value is out of range.
    """
    broken = _failed_rules(config, header_floor)
    if broken:
        raise ConfigError(broken[0])
    return config


def _failed_rules(config: SupervisorConfig, header_floor: int | None) -> list[str]:
    """Return the messages of every range rule this configuration fails.

    Returns
    -------
    list[str]
        One message per failed rule, in rule order.
    """
    return [
        message for holds, message in _range_rules(header_floor) if not holds(config)
    ]


def _range_rules(
    header_floor: int | None,
) -> tuple[tuple[cabc.Callable[[SupervisorConfig], bool], str], ...]:
    """Return the closed validation rules for one pass.

    Returns
    -------
    tuple[tuple[Callable[[SupervisorConfig], bool], str], ...]
        The ordered rules and the message each reports when it fails.
    """
    return (
        (
            lambda config: config.pool_backend in {"local", "guildmaster"},
            "invalid pool_backend",
        ),
        (lambda config: config.slots >= 1, "slots must be a positive integer"),
        (lambda config: config.cache_mode in CACHE_MODES, _CACHE_MODE_ERROR),
        (
            lambda config: (
                config.cache_mode != "kache" or config.kache_socket is not None
            ),
            _KACHE_SOCKET_ERROR,
        ),
        (
            lambda config: config.cache_recovery in CACHE_RECOVERY_POLICIES,
            (f"cache_recovery must be one of {', '.join(CACHE_RECOVERY_POLICIES)}"),
        ),
        (
            lambda config: config.cache_outcomes in CACHE_OUTCOMES,
            f"cache_outcomes must be one of {', '.join(CACHE_OUTCOMES)}",
        ),
        (
            lambda config: (
                config.cache_outcomes != "record" or config.cache_mode == "sccache"
            ),
            'cache_outcomes="record" requires cache_mode="sccache"',
        ),
        *config_retention.retention_rules(header_floor),
        *config_priority.priority_rules(),
        (
            lambda config: (
                min(config.cancel_grace_seconds, config.drain_timeout_seconds) > 0
            ),
            "grace and drain timeouts must be positive",
        ),
        (
            lambda config: (
                oom_rank.MIN_SCORE
                <= config.compiler_oom_score_adj
                <= oom_rank.MAX_SCORE
            ),
            (
                "compiler_oom_score_adj must be between "
                f"{oom_rank.MIN_SCORE} and {oom_rank.MAX_SCORE}"
            ),
        ),
        (
            lambda config: config.compilers_slice.endswith(".slice"),
            "compilers_slice must name a slice unit",
        ),
    )
