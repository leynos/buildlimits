"""The closed vocabulary of trace spans.

Trace spans have an outcome vocabulary separate from request metrics. The
journal adapter consumes these fixed tables instead of copying trace tokens,
and :mod:`buildlimits.metrics_schema` takes the failure categories from here.
Nothing here imports anything.
"""

FAILURE_CATEGORIES = frozenset({
    "none",
    "scope_placement",
    "launch_release",
    "restart_refusal",
    "supervisor_unavailable",
    "adapter_error",
    "requester_unavailable",
    "cancelled",
    "internal_error",
    "unknown",
    "statistics_query",
    "store_io",
    "salt",
    "lease_custody_refused",
    "lease_custody_timeout",
    "lease_custody_unavailable",
    "invalid_offer",
    "descriptor_unavailable",
    "custodian_unavailable",
    "nested_lease_refused",
})
TRACE_OPERATIONS = frozenset({
    "scope_placement",
    "adapter_restart_retry",
    "statistics_read",
    "admission_selection",
    "outcome_store_load",
    "outcome_store_save",
    "outcome_store_compact",
})
TRACE_OUTCOMES = frozenset({
    "admitted",
    "restarting",
    "launch_failed",
    "requester_gone",
    "release_failed",
    "retry_exhausted",
    "failed",
    "cancelled",
    "unknown",
    "completed",
})
TRACE_STOP_MODES = frozenset({"none", "graceful", "immediate", "unknown"})
