Feature: Cancelled cached work is attributed or recovered
  A cancelled requester can leave accepted work detached in the managed cache.
  When the cache shows no compiler tree for it, the token returns by
  attribution. When a compiler remains visible, the token stays held until the
  operator's own recovery has stopped and proved the cache empty.

  Scenario: Two cancelled cached requesters with no visible work return their tokens
    Given a supervisor with 2 slots composing builds with sccache
    And a fixture jobserver the managed cache waits on before it spawns a compiler
    When two cached builds wait for a compiler slot before any compiler spawns
    And both builds are killed while they wait
    Then both tokens return once no compiler is visible
    And admission readiness is restored

  Scenario: A cancelled requester with a visible compiler is released by verified recovery
    Given a supervisor with 2 slots composing builds with sccache
    And a fixture jobserver the managed cache waits on before it spawns a compiler
    When a cached build waits for a compiler slot before any compiler spawns, with a blocked compiler
    And the jobserver releases the slot so the cache starts the compiler
    And the build is killed while its compiler runs
    Then the killed build's token stays held for the visible compiler
    When the operator recovers the shared admission and waits for it
    Then the recovery completes and frees the held token
    And the cache was restarted after its accounting
    And the cache refuses to start again while the restart barrier is present