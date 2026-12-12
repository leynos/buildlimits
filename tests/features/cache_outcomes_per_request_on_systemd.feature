Feature: Labelling cache outcomes per request under a real user manager
  Background:
    Given an isolated supervisor with cache_outcomes "record" and a scripted fake sccache

  Scenario: A hit and a miss are labelled from the shim's own evidence
    Given the fake sccache scripts "hit" then "miss"
    When two labelled compiles run one after the other
    Then the journal has per-request cache_outcome events "hit" then "miss"
    And build-limits-status counts 2 labelled outcomes

  Scenario: Concurrent requests are labelled apart with no quiet point
    Given the fake sccache scripts "hit" then "miss"
    When two labelled compiles run at the same time
    Then the journal has per-request cache_outcome results "hit" and "miss"

  Scenario: A client that compiles in its own scope is not cached
    Given the fake sccache scripts "client_fallback" then "hit"
    When two labelled compiles run one after the other
    Then the journal has per-request cache_outcome events "not_cached" then "hit"
