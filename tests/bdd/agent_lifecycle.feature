Feature: Agent lifecycle
  systemd sends the same SIGTERM for `systemctl restart` and `systemctl stop`, so
  the signal cannot say whether the agent should survive. The default is
  therefore to preserve the agent, because a restart is the common case and the
  agent holds the session the operator is talking to. Only an explicit intent
  stops it: SIGINT from a human, or the marker written by `scripts/stop.sh`.

  A marker older than the current run is discarded rather than honoured, because
  it outlived the run that should have consumed it. Honouring it later would stop
  the agent of a run the operator never asked to stop.

  An explicit stop asks the agent to leave; it does not kill it. The CLI refuses
  a graceful exit while the agent is mid-turn, and that refusal is an answer
  about the agent's state, so the listener leaves the agent running and keeps the
  target record for the next start to adopt. Only a graceful stop that was
  delivered and then not honoured may fall back to a signal. The unit tests
  `test_stop_leaves_a_busy_agent_running_instead_of_signalling_it` and
  `test_a_mid_task_agent_survives_an_explicit_stop` prove that path, because the
  harness agent here is a fake that cannot be busy.

  Scenario: A restart preserves the agent
    Given the bridge is running
    When the listener exits for a restart
    Then the agent was not stopped
    And the log contains "preserving agent: this exit is a restart, not an explicit stop"

  Scenario: An explicit stop stops the agent
    Given the bridge is running
    When the listener exits for an explicit stop
    Then the agent was stopped
    And the log contains "stopping agent: an explicit stop was requested"

  Scenario: A fresh stop marker stops the agent
    Given the bridge is running
    And a stop marker was written just now
    When the listener exits for a restart
    Then the agent was stopped
    And the log contains "consumed explicit stop marker"

  Scenario: A consumed marker cannot stop the agent on a later restart
    Given the bridge is running
    And a stop marker was written just now
    When the listener exits for a restart
    Then the stop marker was removed

  Scenario: A stale stop marker is discarded
    Given the bridge is running
    And a stop marker was written 60 seconds ago
    When the listener exits for a restart
    Then the agent was not stopped
    And the log contains "discarding stale stop marker"
    And the stop marker was removed
