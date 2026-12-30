Feature: Shared active compiler diagnostics
  Scenario: The managed adapter subprocess identifies the same active crate as the wrapper fixture
    Given the standalone wrapper's active pulse
    When the adapter runs for the shared interval
    Then both identify the active crate without claiming queue state
