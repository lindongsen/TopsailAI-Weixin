Feature: Outbound reply
  The agent answers through the bridge socket. A final answer goes to the
  conversation that is waiting for it, a mid-turn reply reaches the operator
  immediately without stealing the final answer's recipient, and a notice
  reports what the agent is waiting for.

  Scenario: A final answer goes to the waiting conversation
    Given the bridge is running
    And the operator has just sent a message
    When the agent sends the final answer "here is the result"
    Then the answer is sent to the operator
    And the answer carries the conversation context token

  Scenario: A second final answer is not sent twice
    Given the bridge is running
    And the operator has just sent a message
    When the agent sends the final answer "here is the result"
    And the agent sends the final answer "here is the result"
    Then the second answer reports that nothing was sent

  Scenario: A final answer with nothing pending is not sent anywhere
    Given the bridge is running
    When the agent sends the final answer "unprompted"
    Then the answer reports that nothing was sent
    And the reason is that no reply is pending

  Scenario: A message without a context token is dropped and recorded
    Given the bridge is running
    When a message arrives without a context token
    Then the message is not delivered to the agent
    And the log records that the message was skipped for a missing context token

  Scenario: A mid-turn reply is marked and keeps the recipient
    Given the bridge is running
    And the operator has just sent a message
    When the agent sends a mid-turn reply "still working on it"
    Then the operator receives the marked reply "still working on it"
    And the final answer still reaches the operator

  Scenario: A notice is unmarked and keeps the recipient
    Given the bridge is running
    And the operator has just sent a message
    When the agent sends a notice "waiting for your input"
    Then the operator receives "waiting for your input"
    And the final answer still reaches the operator

  Scenario: An unknown action is rejected
    Given the bridge is running
    When the bridge receives the action "teleport"
    Then the bridge reports an error naming the unknown action

  Scenario: An invalid request is rejected
    Given the bridge is running
    When the bridge receives malformed JSON
    Then the bridge reports that the request was not valid JSON

  Scenario: An oversized request is rejected
    Given the bridge is running
    When the bridge receives a request larger than the limit
    Then the bridge reports that the request was empty or oversized

  Scenario: An empty recipient is rejected
    Given the bridge is running
    When the agent sends text to an empty recipient
    Then the bridge reports that the recipient must not be empty

  Scenario: An empty text is rejected
    Given the bridge is running
    When the agent sends an empty final answer
    Then the bridge reports that the text must not be empty
