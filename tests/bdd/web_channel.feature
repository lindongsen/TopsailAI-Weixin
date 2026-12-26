Feature: Local web channel
  The web channel is a bridge client beside the listener: it shows the messages
  the bridge has received and lets the operator type one message, which is fed
  through the listener's own inbound intake and mirrored to WeChat. It never
  owns the bot token and never shows who is talking to the bot.

  Scenario: The page shows the message the bridge received
    Given the bridge is running with an allowlist of the operator
    And the web channel is running against the bridge socket
    When the operator sends the text "hello from wechat"
    And the page asks for the recent messages
    Then the page shows "hello from wechat"
    And the page shows no user id

  Scenario: A message typed on the web reaches the agent and is mirrored
    Given the bridge is running with an allowlist of the operator
    And the operator has just sent a message
    And the web channel is running against the bridge socket
    When the operator types "hello from the web" on the page
    Then the agent receives exactly "hello from the web"
    And the message is sent to the operator

  Scenario: A foreign Host header is refused
    Given the bridge is running with an allowlist of the operator
    And the web channel is running against the bridge socket
    When a page on another origin asks for the recent messages
    Then the web channel refuses the request

  Scenario: The channel refuses to send when no operator is configured
    Given the bridge is running
    And the web channel is running without an operator
    When the operator types "hello from the web" on the page
    Then the web channel refuses the send
    And the agent receives nothing
