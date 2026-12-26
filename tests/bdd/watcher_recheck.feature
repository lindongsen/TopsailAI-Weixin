Feature: Watcher waiting_input confirmation
  A session that blocks on input often resumes within seconds, so the watcher
  confirms a `waiting_input` transition once after a delay and reports it only
  when the session is still blocked. The confirmation runs off the poll loop, so
  the watcher keeps polling while it waits.

  Scenario: A session that resumes during the confirmation is not reported
    Given the bridge is running with a watcher confirmation delay of 1.5 seconds
    And the cluster answers "list" with a session in state "running"
    When the watcher observes the session in state "waiting_input"
    And the session returns to state "running" before the confirmation
    Then the watcher drops the waiting_input report
    And the agent received no watcher report

  Scenario: A session still blocked after the confirmation is reported
    Given the bridge is running with a watcher confirmation delay of 1.5 seconds
    And the cluster answers "list" with a session in state "running"
    When the watcher observes the session in state "waiting_input"
    Then the watcher delivers the waiting_input report
    And the agent received one watcher report
