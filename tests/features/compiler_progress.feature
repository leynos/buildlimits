Feature: Shared active compiler diagnostics
  Scenario: The standalone wrapper and managed adapter agree on active work
    Given the standalone wrapper's active pulse
    When the adapter runs for the shared interval
    Then both identify the active crate without claiming queue state
