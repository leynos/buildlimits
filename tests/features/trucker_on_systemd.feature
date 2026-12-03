Feature: Trucker composition on a real systemd user manager
  Trucker runs the compiler as a child of its wrapper inside the admitted
  group's own scope, and starts background helpers that inherit that scope.
  These scenarios exercise that shape end to end, including the ways it
  degrades: an unusable Trucker and a helper that outlives its wrapper.

  Scenario: A Trucker build runs inside its group's scope and returns its token
    Given a supervisor with 1 slot composing builds with Trucker
    When a build runs through Trucker
    Then the compiler ran inside the build's scope
    And the compiler's parent is the Trucker client
    And the slot is free again

  Scenario: A helper outliving the wrapper keeps the token until the scope empties
    Given a supervisor with 1 slot composing builds with Trucker and a five second grace
    When a Trucker build leaves a helper outliving the wrapper
    Then the helper runs in the build's scope
    And the token stays held while the helper lives
    And the helper is killed when the grace expires
    And the slot is free again

  Scenario: A cancelled Trucker group leaves no processes behind
    Given a supervisor with 1 slot composing builds with Trucker and a five second grace
    When a Trucker build starting a background process is cancelled
    Then no process from that group survives
    And the slot is free again

  Scenario: A missing Trucker executable compiles directly with a notice
    Given a supervisor with 1 slot composing builds with Trucker but no Trucker installed
    When a build runs while Trucker is unavailable
    Then the build was not started through the Trucker client
    And the build's standard error says Trucker is unavailable
    And the build admits one direct fallback