"""Stable status fixtures for incomplete guard observations."""

GUARD_STATES: dict[str, tuple[dict[str, object], str]] = {
    name: (
        {
            "capacity": 2,
            "held": 0,
            "healthy": True,
            "caching": True,
            "stray_kache_processes": pids,
            "stray_kache_observation_source": source,
            "stray_kache_observation_complete": False,
        },
        expected,
    )
    for name, source, pids, expected in (
        ("guard-unavailable", "unavailable", [], "kache guard observation unavailable"),
        ("guard-empty", "last_guard_poll", [], "incomplete and potentially stale"),
        (
            "guard-partial",
            "last_guard_poll",
            [4242],
            "incomplete and potentially stale",
        ),
    )
}
