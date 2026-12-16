Feature: Destructive commands
  `/stop` and `/clean` destroy a running session, so neither runs on the first
  message. The first message resolves the exact target and mints a short code
  while running nothing; the code must come back before the bridge acts. Success
  is judged from the receipt, not the exit code, because a rejected kill still
  exits zero. The cluster CLI is a real subprocess here, so the argv recorded is
  the argv the bridge actually built.

  Scenario: Stop mints a code and runs nothing
    Given the bridge is running
    And the cluster lists one session "wa-1" on endpoint "ep-1" with resource "cs-1" and generation "g-1"
    When the operator sends "/stop wa-1"
    Then the reply contains "/stop is waiting for confirmation. Nothing has run yet."
    And the reply contains "endpoint: ep-1"
    And the reply contains "resource: cs-1"
    And the reply contains "generation: g-1"
    And the reply contains "code: "
    And the cluster was called exactly once with "list|--json"
    And the agent received nothing

  Scenario: Clean mints a code and runs nothing
    Given the bridge is running
    And the cluster lists one session "wa-1" on endpoint "ep-1" with resource "cs-1" and generation "g-1"
    When the operator sends "/clean wa-1"
    Then the reply contains "/clean is waiting for confirmation. Nothing has run yet."
    And the cluster was called exactly once with "list|--json"
    And the agent received nothing

  Scenario: Confirming runs the destructive command with yes and json
    Given the bridge is running
    And the cluster lists one session "wa-1" on endpoint "ep-1" with resource "cs-1" and generation "g-1"
    And the cluster answers "stop" with receipt "applied"
    When the operator sends "/stop wa-1"
    And the operator confirms the code from the last reply
    Then the reply contains "/stop done"
    And the last cluster call was "stop|ep-1|cs-1|g-1|--yes|--json"

  Scenario: A wrong code is refused and consumes the code
    Given the bridge is running
    And the cluster lists one session "wa-1" on endpoint "ep-1" with resource "cs-1" and generation "g-1"
    When the operator sends "/stop wa-1"
    And the operator sends "/confirm zzzzzz"
    Then the reply contains "That confirmation code is wrong."
    And the cluster was called exactly once with "list|--json"

  Scenario: An expired code is refused
    Given the bridge is running with a confirmation lifetime of 0.001 seconds
    And the cluster lists one session "wa-1" on endpoint "ep-1" with resource "cs-1" and generation "g-1"
    When the operator sends "/stop wa-1"
    And the operator confirms the code from the last reply
    Then the reply contains "That confirmation code has expired."
    And the cluster was called exactly once with "list|--json"

  Scenario: A stranger's code does not consume the operator's confirmation
    Given the bridge is running
    And the cluster lists one session "wa-1" on endpoint "ep-1" with resource "cs-1" and generation "g-1"
    And the cluster answers "stop" with receipt "applied"
    When the operator sends "/stop wa-1"
    And a stranger sends the code from the last reply
    Then the agent received the stranger message
    When the operator confirms the code from the last reply
    Then the reply contains "/stop done"

  Scenario: A rejected receipt is reported as not done
    Given the bridge is running
    And the cluster lists one session "wa-1" on endpoint "ep-1" with resource "cs-1" and generation "g-1"
    And the cluster answers "stop" with receipt "rejected"
    When the operator sends "/stop wa-1"
    And the operator confirms the code from the last reply
    Then the reply contains "/stop NOT done"
    And the reply contains "status: rejected"
    And the reply contains "reason: receipt status is rejected: target_not_found"
    And the reply contains "The action is not proven to have taken effect."

  Scenario: A code shaped message is not delivered to the agent while a confirmation is pending
    Given the bridge is running
    And the cluster lists one session "wa-1" on endpoint "ep-1" with resource "cs-1" and generation "g-1"
    When the operator sends "/stop wa-1"
    And the operator sends "abcdef"
    Then the reply contains "That confirmation code is wrong."
    And the agent received nothing

  Scenario: An unknown session is refused without minting a code
    Given the bridge is running
    And the cluster lists one session "wa-1" on endpoint "ep-1" with resource "cs-1" and generation "g-1"
    When the operator sends "/stop wa-9"
    Then the reply contains "no session matches `wa-9`"
    And the reply does not contain "code: "
    And the cluster was called exactly once with "list|--json"
