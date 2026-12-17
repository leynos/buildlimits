"""What each W1 model's matrix is expected to show.

The judgement in :mod:`test_model_check_e2e` reads these tables against the
artefacts ``make model-check`` wrote. They are data about the models rather than
logic about the judgement, so they live apart from it, and adding a model half
means adding one entry to each table here.
"""

PROPERTIES = {
    "coupling": ("S1", "S2", "L4a"),
    "transaction": ("S2", "L1", "L3", "L4b"),
    "priority": ("S2", "Q3", "L2"),
}
"""The properties each model claims on ``head``, in declaration order."""

PROBES = {
    "coupling": (
        "GroupRunning",
        "GroupDraining",
        "CachedAndUncachedRunTogether",
        "StopTakenProbe",
        "RefusalTaken",
    ),
    "transaction": (
        "StopIssued",
        "TokenReleasedByAccounting",
        "ReachesRestarting",
        "GroupServerDrain",
    ),
    "priority": (
        "PreferredPromoted",
        "OrdinaryBypassed",
        "PromotionRefused",
        "TrackedAdmitted",
    ),
}
"""The non-vacuity probes each model requires ``head`` to satisfy."""

MUTANTS = {
    "coupling": {
        "head-no-cached-guard": "S1",
        "head-no-manager-guard": "S1",
    },
    "transaction": {
        "head-no-stale-proof": "L1",
        "head-no-grace-deadline": "L1",
        "head-unknown-roots": "L1",
        "head-no-accounting-release": "L1",
        "head-unfair-leader-exits": "L3",
    },
    "priority": {
        "head-no-bypass-guard": "Q3",
        "head-starved-ordinary": "L2",
    },
}
"""Each mutant and the property it must still break."""

CONTROLS = {
    "coupling": {
        "head-free-selection": {
            "S1": "holds",
            "S2": "holds",
            "L4a": "holds",
            "TrackedBypassed": "reached",
        },
    },
    "transaction": {
        "head-retention-idle-queue": {"L1": "holds"},
    },
    "priority": {
        "head-fifo": {"L2": "holds"},
    },
}
"""Each control and the expectations it must show are met.

A control disables the same mechanism a mutant does, but in an environment
where the contract permits the result. ``head-free-selection`` lifts the
tracked request's first-in, first-out guard, so the coupling model grants
either class at every arrival. It must keep the
three safety properties and reach the probe that shows a request of the other
class really went past the tracked one. It claims no liveness: see ADR 017.
``head-retention-idle-queue`` keeps the
token retained for ever while the queue empties between requests, which RFC
0001 RC5 says is not a starvation failure, so L1 must hold. Without it the
demand qualification would be prose with no run behind it. ``head-fifo`` sets
the bypass limit to zero, the production default, and must still make queue
progress: it is the evidence that leaving ``admission_priority`` off changes
nothing.
"""
