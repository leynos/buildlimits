Feature: Compiles rank above the control plane for the OOM killer
  The supervisor and the managed cache server run at the user manager's
  oom_score_adj floor. Each admitted compile is raised above it, so the kernel
  prefers a compile to the control plane when memory runs out. A compile and
  everything it starts inherit the score, whichever way the build is cached.

  Scenario: A direct compile and its children run at the default score
    Given a supervisor with 1 slot
    When a build records its own score and its child's score
    Then the compiler and its child both run at score 800
    And the supervisor keeps the score it had

  Scenario: A configured score replaces the default
    Given a supervisor with 1 slot ranking compiles at 650
    When a build records its own score and its child's score
    Then the compiler and its child both run at score 650

  Scenario: A kache compile and its wrapper run at the default score
    Given a supervisor with 1 slot composing builds with kache
    When a build records its own score and its child's score
    Then the compiler and its child both run at score 800

  Scenario: A compile that falls back from a down sccache server is ranked
    Given a supervisor with 1 slot composing builds with sccache whose server is down
    When a build records its own score and its child's score
    Then the compiler and its child both run at score 800
    And the supervisor keeps the score it had
