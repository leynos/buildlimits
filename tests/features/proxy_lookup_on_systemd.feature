Feature: Proxy lookup observability without cache outcomes
  Scenario Outline: A real lookup reaches status and the journal once
    Given a supervisor with cache outcome recording "<mode>"
    When one compile uses a delayed rustup proxy
    Then status and journal report one proxy lookup without duplicate admission fields

    Examples:
      | mode   |
      | off    |
      | record |
