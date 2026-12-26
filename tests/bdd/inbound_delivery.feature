Feature: Inbound delivery
  The bridge receives WeChat messages and hands them to the agent.
  Only allowlisted humans reach the agent, bot echoes never do, and the
  operator is told what happened to the message.

  Scenario: A text message reaches the agent verbatim
    Given the bridge is running
    When the operator sends the text "hello there"
    Then the agent receives exactly "hello there"

  Scenario: A multi-line message keeps its line breaks
    Given the bridge is running
    When the operator sends the text "first line\nsecond line"
    Then the agent receives exactly "first line\nsecond line"

  Scenario Outline: A lone special character is silently ignored
    Given the bridge is running
    When the operator sends the text "<text>"
    Then the agent receives nothing
    And no message is sent to the operator
    And the log records that a single special character was ignored

    Examples:
      | text |
      | 、   |

  Scenario: An ignored lone special character delivers a cached reply
    Given the bridge is running
    And the operator has just sent a message
    And the platform is failing every send
    When the agent sends the final answer "here is the result"
    And the platform accepts sends again
    And the operator sends the text "、"
    Then the cached reply "here is the result" is delivered to the operator
    And the ignored message starts no agent turn
    And the log records that a single special character was ignored

  Scenario: A single CJK ideograph is not silently ignored
    Given the bridge is running
    When the operator sends the text "中"
    Then a refusal message is sent to the operator

  Scenario: A real slash command is not silently ignored
    Given the bridge is running
    When the operator sends the text "/exit"
    Then the agent receives exactly "/exit"

  Scenario: A multi-character message is not silently ignored
    Given the bridge is running
    When the operator sends the text "谢谢"
    Then the agent receives exactly "谢谢"

  Scenario: A message from a stranger is dropped
    Given the bridge is running with an allowlist of the operator
    When a stranger sends the text "let me in"
    Then the agent receives nothing
    And the log records that the message was dropped

  Scenario: A bot echo is never delivered
    Given the bridge is running
    When the bot echoes the text "my own answer"
    Then the agent receives nothing

  Scenario: A full queue drops the message and says so
    Given the bridge is running with a queue of 1
    And the agent is holding the first message
    When the operator sends the queued text "first message please"
    And the operator sends the queued text "second message please"
    And the operator sends the queued text "third message please"
    Then the log records that the delivery queue was full
    And the agent never receives "third message please"

  Scenario: The operator is told the message arrived
    Given the bridge is running
    When the operator sends the text "hello there"
    Then a status message is sent to the operator
    And every status message carries the status marker

  Scenario: Progress reporting can be turned off
    Given the bridge is running without progress reporting
    When the operator sends the text "hello there"
    Then the agent receives exactly "hello there"
    And no status message is sent

  Scenario: A burst of messages sends the receipts once
    Given the bridge is running
    When the operator sends two messages in a row
    Then the agent receives both messages
    And the two per-message receipts are sent once
