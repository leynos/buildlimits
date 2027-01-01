"""Fixed status documents and their expected operator-facing summary lines."""

_WAITING = {
    "request": 7,
    "label": "serde",
    "directory": "<project>",
    "waiting_seconds": 12.5,
}
_RUNNING = {
    "group": "g3",
    "request": 5,
    "state": "running",
    "cached": True,
    "label": "tokio",
    "directory": "<project>",
    "running_seconds": 40.0,
}

STATES: dict[str, tuple[dict[str, object], str]] = {
    "descriptors": (
        {
            "healthy": True,
            "descriptors": {
                "open": 1277,
                "soft_limit": 524288,
                "hard_limit": 524288,
                "sampling_errno": None,
            },
        },
        "open descriptors 1277, soft limit 524288, hard limit 524288",
    ),
    "unavailable-descriptors": (
        {
            "healthy": True,
            "descriptors": {
                "open": None,
                "soft_limit": 524288,
                "hard_limit": 524288,
                "sampling_errno": 24,
            },
        },
        "open descriptors unavailable (errno 24)",
    ),
    "unlimited-descriptors": (
        {
            "healthy": True,
            "descriptors": {
                "open": 12,
                "soft_limit": -1,
                "hard_limit": -1,
                "sampling_errno": None,
            },
        },
        "open descriptors 12, soft limit unlimited, hard limit unlimited",
    ),
    "cached": (
        {
            "capacity": 4,
            "held": 0,
            "healthy": True,
            "caching": True,
            "cache_mode": "sccache",
        },
        "capacity 4, held 0, healthy, caching through sccache",
    ),
    "blocked-admission": (
        {
            "capacity": 4,
            "held": 4,
            "healthy": True,
            "caching": True,
            "admission": {
                "state": "blocked",
                "ready": False,
                "reason": "4 server-drain slots retained; operator recovery required",
                "running": 0,
                "draining": 0,
                "server_drain": 4,
                "queued": 1,
            },
        },
        "admission blocked: 4 server-drain slots retained; operator recovery required",
    ),
    "draining-admission": (
        {
            "capacity": 4,
            "held": 4,
            "healthy": True,
            "caching": False,
            "cache_mode": "sccache",
            "admission": {
                "state": "draining",
                "ready": True,
                "reason": "4 server-drain slots retained; recovery is in accounting",
                "running": 0,
                "draining": 0,
                "server_drain": 4,
                "queued": 1,
            },
        },
        "admission draining: 4 server-drain slots retained; recovery is in accounting",
    ),
    "closing-admission": (
        {
            "capacity": 4,
            "held": 0,
            "healthy": True,
            "caching": True,
            "admission": {
                "state": "closing",
                "ready": False,
                "reason": "supervisor is closing",
                "running": 0,
                "draining": 0,
                "server_drain": 0,
                "queued": 0,
            },
        },
        "admission closing: supervisor is closing",
    ),
    "unhealthy-admission": (
        {
            "capacity": 4,
            "held": 1,
            "healthy": False,
            "caching": True,
            "admission": {
                "state": "unhealthy",
                "ready": False,
                "reason": "supervisor is unhealthy",
                "running": 1,
                "draining": 0,
                "server_drain": 0,
                "queued": 0,
            },
        },
        "admission unhealthy: supervisor is unhealthy",
    ),
    "legacy-missing-admission": (
        # Pre-selectable backend: no ``cache_mode``, which still means sccache.
        {"capacity": 4, "held": 0, "healthy": True, "caching": True},
        "capacity 4, held 0, healthy, caching through sccache",
    ),
    "legacy-non-dictionary-admission": (
        {
            "capacity": 4,
            "held": 0,
            "healthy": True,
            "caching": True,
            "admission": "not a structured section",
        },
        "capacity 4, held 0, healthy, caching through sccache",
    ),
    "restarting": (
        {
            "capacity": 4,
            "held": 2,
            "healthy": True,
            "restarting": True,
            "caching": True,
            "queued": [_WAITING],
            "groups": [_RUNNING],
        },
        "healthy, restarting once running groups finish, caching through sccache",
    ),
    "unreachable-cache": (
        {
            "capacity": 4,
            "held": 0,
            "healthy": True,
            "caching": False,
            "cache_mode": "sccache",
        },
        "sccache unreachable, compiling directly",
    ),
    "guildmaster-pool": (
        {
            "capacity": 4,
            "held": 1,
            "healthy": True,
            "caching": True,
            "cache_mode": "sccache",
            "pool_backend": "guildmaster",
            "pool_scope": "shared",
            "capacity_source": "configured",
        },
        (
            "capacity 4, held 1, healthy, caching through sccache, pool guildmaster "
            "(shared, configured capacity)"
        ),
    ),
    "direct": (
        {
            "capacity": 4,
            "held": 0,
            "healthy": True,
            "caching": False,
            "cache_mode": "direct",
        },
        "capacity 4, held 0, healthy, compiling directly",
    ),
    **{
        f"{stage}-stop": (
            {
                "capacity": 1,
                "held": 1,
                "healthy": True,
                "caching": True,
                "groups": [_RUNNING],
                "stop_stage": stage,
            },
            (
                f"stop {stage}: waiting for compiler groups to finish accounting, and "
                "the journal names the counts"
            ),
        )
        for stage in ("slow", "blocked")
    },
    "unhealthy": (
        {"capacity": 4, "held": 1, "healthy": False, "caching": True},
        "UNHEALTHY",
    ),
    "health-reason": (
        {
            "capacity": 4,
            "held": 1,
            "healthy": False,
            "caching": True,
            "health_reason": "internal error; draining before exit",
        },
        "unhealthy reason: internal error; draining before exit",
    ),
    "drain-fault": (
        {
            "capacity": 4,
            "held": 1,
            "healthy": False,
            "caching": True,
            "drain_fault": "manager query failed: connection refused",
            "groups": [{**_RUNNING, "state": "server-drain"}],
        },
        "drain check failed; tokens retained: manager query failed: connection refused",
    ),
    "drain-fault-kind": (
        {
            "capacity": 4,
            "held": 1,
            "healthy": False,
            "caching": True,
            "drain_fault_kind": "live_work",
            "drain_fault": "retained detached work: live sccache service",
        },
        "drain fault kind: live_work",
    ),
    "live-work-guidance": (
        {
            "capacity": 4,
            "held": 1,
            "healthy": False,
            "caching": True,
            "drain_fault_kind": "live_work",
            "drain_fault": "retained detached work: live sccache service",
            "recovery_action": "Run build-limits-recover to stop the managed cache.",
        },
        "drain fault kind: live_work",
    ),
    "recovery-action": (
        {
            "capacity": 4,
            "held": 1,
            "healthy": False,
            "caching": True,
            "recovery_action": "restore manager query transport; do not release tokens",
        },
        (
            "required recovery action: restore manager query transport; "
            "do not release tokens"
        ),
    ),
    "missing-group-label": (
        {
            "capacity": 1,
            "held": 1,
            "healthy": False,
            "caching": True,
            "groups": [{**_RUNNING, "state": "server-drain", "label": None}],
        },
        (
            "g3 server-drain (cached): request metadata unavailable; "
            "retaining compiler token"
        ),
    ),
    "missing-group-directory": (
        {
            "capacity": 1,
            "held": 1,
            "healthy": False,
            "caching": True,
            "groups": [{**_RUNNING, "state": "server-drain", "directory": None}],
        },
        (
            "g3 server-drain (cached): request metadata unavailable; "
            "retaining compiler token"
        ),
    ),
    "missing-group-duration": (
        {
            "capacity": 1,
            "held": 1,
            "healthy": True,
            "caching": True,
            "groups": [{**_RUNNING, "running_seconds": None}],
        },
        "g3 running (cached): tokio in <project>, duration unavailable",
    ),
    "queued": (
        {
            "capacity": 1,
            "held": 1,
            "healthy": True,
            "caching": True,
            "queued": [_WAITING],
        },
        "waiting 12.5s: serde in <project>",
    ),
    "recovering": (
        {
            "capacity": 1,
            "held": 1,
            "healthy": True,
            "caching": True,
            "cache_recovery": {
                "phase": "stopping",
                "attempts": 2,
                "last_fault": "cannot stop the managed cache",
                "retry_in": 60.0,
            },
        },
        "cache recovery stopping: next attempt in 60.0s, attempts 2",
    ),
    "recovered": (
        {
            "capacity": 1,
            "held": 0,
            "healthy": True,
            "caching": True,
            # A finished transaction renders no recovery line.
            "cache_recovery": {
                "phase": "idle",
                "attempts": 0,
                "last_fault": None,
                "retry_in": 0.0,
            },
        },
        "capacity 1, held 0, healthy, caching through sccache",
    ),
    "group": (
        {
            "capacity": 1,
            "held": 1,
            "healthy": True,
            "caching": True,
            "groups": [_RUNNING],
        },
        "g3 running (cached): tokio in <project>, 40.0s",
    ),
    "outcomes-enabled": (
        {
            "capacity": 2,
            "held": 0,
            "healthy": True,
            "caching": True,
            "cache_outcomes": {
                "enabled": True,
                "attributed": 1,
                "readings": 2,
                "last_reason": "no_quiet_point",
            },
        },
        (
            "cache outcomes recording: 1 attributed, 2 readings; "
            "last reason no_quiet_point"
        ),
    ),
    "outcomes-disabled": (
        {
            "capacity": 2,
            "held": 0,
            "healthy": True,
            "caching": True,
            "cache_outcomes": {"enabled": False, "reason": "recorder_disabled"},
        },
        "cache outcomes disabled after an internal failure",
    ),
    "outcomes-disabled-with-reason": (
        {
            "capacity": 2,
            "held": 0,
            "healthy": True,
            "caching": True,
            "cache_outcomes": {
                "enabled": False,
                "attributed": 1,
                "readings": 2,
                "last_reason": "no_quiet_point",
            },
        },
        (
            "cache outcomes disabled after an internal failure; "
            "last reason no_quiet_point"
        ),
    ),
}
