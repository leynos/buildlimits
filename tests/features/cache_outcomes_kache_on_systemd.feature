Feature: Labelling kache cache outcomes per request under a real user manager
  Background:
    Given an isolated supervisor with cache_outcomes "record" composing builds with kache

  Scenario: A miss and a hit are labelled from kache's own event log
    When a kache build logging "miss" and then one logging "local_hit" run in turn
    Then the journal has kache cache_outcome results "miss" then "hit"
    And build-limits-status counts 2 labelled outcomes

  Scenario: A request kache logged nothing for is withheld, never labelled a hit
    When a kache build logging "silent" runs
    Then the journal has an unattributed cache_outcome with reason "kache_evidence_missing"

  Scenario: A second writer in the window withholds the label
    When a kache build logging "hit_twice" runs
    Then the journal has an unattributed cache_outcome with reason "kache_ambiguous"
    And build-limits-status counts 2 kache log events
