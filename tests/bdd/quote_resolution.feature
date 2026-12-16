Feature: Quote resolution
  WeChat does not always repeat the body of a quoted message. A quote of a
  message the bot itself sent arrives as a bare pointer carrying only a msg_id,
  so the bridge must recover the body from what it already observed, and must
  say plainly when the body is genuinely absent from the wire message.

  Scenario: A text quote renders ahead of the operator's own text
    Given the bridge is running
    When the operator quotes the text "the quoted words" and says "my comment"
    Then the agent receives a quote of "the quoted words" followed by "my comment"

  Scenario: A long quote is truncated with an explicit marker
    Given the bridge is running
    When the operator quotes a message of 600 characters and says "my comment"
    Then the delivered quote keeps only 500 characters
    And the delivered quote carries the truncation marker

  Scenario: A quoted image is named rather than decoded
    Given the bridge is running
    When the operator quotes an image and says "what is this"
    Then the agent receives a quote of "[quoted image]" followed by "what is this"

  Scenario: A quote of a bot message resolves from the local record
    Given the bridge is running
    And the bot has already said "my own answer"
    When the operator quotes the bot message and says "explain that"
    Then the agent receives a quote of "my own answer" followed by "explain that"

  Scenario: An unknown quote id states the content was not provided
    Given the bridge is running
    When the operator quotes an unseen message and says "what was that"
    Then the agent receives a quote stating the content was not provided for type 0

  Scenario: A bot echo is recorded even though it is never delivered
    Given the bridge is running
    When the bot echoes the text "my own answer"
    Then the agent receives nothing
    And the local record contains the bot message

  Scenario: Media secrets never reach the log
    Given the bridge is running
    When the operator quotes an image carrying media secrets and says "look"
    Then the log redacts the media secrets
    And the log never contains the media secret values

  Scenario: The resolution is logged with the id and the prior entry count
    Given the bridge is running
    And the bot has already said "my own answer"
    When the operator quotes the bot message and says "explain that"
    Then the log records the quote resolution as resolved with 1 prior entry
