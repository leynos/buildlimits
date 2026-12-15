Feature: Admission order for a proc-macro behind an ordinary library
  Scenario Outline: The priority switch controls which compile takes the token
    Given a supervisor with priority <mode> and a bypass limit of 2
    When a library and then a proc-macro request admission
    And the pool supplies one token
    Then the <first> compile launches and the <waiting> compile remains queued

    Examples:
      | mode   | first      | waiting    |
      | gating | proc-macro | lib        |
      | off    | lib        | proc-macro |
