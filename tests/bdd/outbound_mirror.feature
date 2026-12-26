Feature: Outbound messages on the web page
  The web channel mirrors the whole conversation, so a message the bridge sent
  to the external WeChat user appears on the page beside the message that
  started it. The page still carries no user id.

  Scenario: A reply sent to WeChat appears on the web page
    Given a bridge running with an allowlist of the operator
    And the operator has messaged the bot
    And a web channel running against the bridge socket
    When the agent sends the final answer "here is the result"
    And the page reads the recent messages
    Then the page shows "here is the result" as a sent message
    And the page shows no user id

  Scenario: A message typed on the page appears as a sent message
    Given a bridge running with an allowlist of the operator
    And the operator has messaged the bot
    And a web channel running against the bridge socket
    When the operator types "hello from the web" on the page
    And the page reads the recent messages
    Then the page shows "hello from the web" as a sent message
