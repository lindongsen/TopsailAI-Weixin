Feature: Slash commands
  The operator drives the bridge from WeChat with slash commands. A command is
  answered by the bridge itself or by the cluster CLI, and its reply never
  reaches the agent. The cluster CLI is a real subprocess in these scenarios, so
  the argv it receives is the argv the bridge actually built.

  Scenario: Help lists the supported commands without calling the cluster
    Given the bridge is running
    When the operator sends "/help"
    Then the reply contains "Supported commands:"
    And the reply contains "/list - "
    And the cluster was never called
    And the agent received nothing

  Scenario: List renders the session listing as readable blocks
    Given the bridge is running
    And the cluster answers "list" with a session listing
    When the operator sends "/list"
    Then the reply contains "Sessions: 1 active on 1 endpoint"
    And the reply contains "1. worker  [running]"
    And the reply contains "messages: 3 in, 4 out"
    And the last cluster call was "list|--json"

  Scenario: Endpoints renders the inventory as readable blocks
    Given the bridge is running
    And the cluster answers "endpoints" with an endpoint listing
    When the operator sends "/endpoints"
    Then the reply contains "Endpoints: 1"
    And the reply contains "1. ep-1  [online]"
    And the last cluster call was "endpoints|--json"

  Scenario: Info passes the session as one argv element
    Given the bridge is running
    And the cluster answers "info" with "detail"
    When the operator sends "/info wa-1"
    Then the reply is "detail"
    And the last cluster call was "info|wa-1"

  Scenario: Messages bounds the output with max chars
    Given the bridge is running
    And the cluster answers "messages" with "history"
    When the operator sends "/messages ep-1 wa-1"
    Then the reply is "history"
    And the last cluster call was "messages|ep-1|wa-1|--max-chars|2000"

  Scenario: Logs bounds the output with a line count
    Given the bridge is running
    And the cluster answers "logs" with "tail"
    When the operator sends "/logs ep-1 wa-1"
    Then the reply is "tail"
    And the last cluster call was "logs|ep-1|wa-1|--lines|100"

  Scenario: Send rejoins the text into one argv element
    Given the bridge is running
    And the cluster answers "send" with "queued"
    When the operator sends "/send ep-1 wa-1 hello there"
    Then the reply is "queued"
    And the last cluster call was "send|ep-1|wa-1|hello there"

  Scenario: Interrupt uses the soft form
    Given the bridge is running
    And the cluster answers "interrupt" with "softened"
    When the operator sends "/interrupt ep-1 wa-1"
    Then the reply is "softened"
    And the last cluster call was "interrupt|soft|ep-1|wa-1"

  Scenario: Resume names the session with a flag
    Given the bridge is running
    And the cluster answers "resume" with "resumed"
    When the operator sends "/resume ep-1 wa-1"
    Then the reply is "resumed"
    And the last cluster call was "resume|ep-1|-s|wa-1"

  Scenario: Result maps to the status subcommand
    Given the bridge is running
    And the cluster answers "status" with "done"
    When the operator sends "/result cmd-9"
    Then the reply is "done"
    And the last cluster call was "status|cmd-9"

  Scenario: Status renders the agent state without calling the cluster
    Given the bridge is running
    When the operator sends "/status"
    Then the reply starts with "Agent status"
    And the reply contains "session: "
    And the cluster was never called

  Scenario: Status groups a live session into readable sections
    Given the bridge is running
    And the bridge recorded a live session with counters
    When the operator sends "/status"
    Then the reply contains "[identity]"
    And the reply contains "[liveness]"
    And the reply contains "[tokens]"
    And the reply contains "[activity]"
    And the reply contains "[problems]"
    And the reply contains "[messages]"
    And the reply contains "total 128K"
    And the reply contains "cache hit 50.0%"
    And the reply contains "live tool calls 129"
    And the reply contains "tools available 28"
    And the reply contains "pid: 4242"
    And the cluster was never called

  Scenario: Status keeps persisted counters for a stopped session
    Given the bridge is running
    And the bridge recorded a stopped session with counters
    When the operator sends "/status"
    Then the reply contains "state: absent"
    And the reply contains "total 128K"
    And the reply contains "no live process"
    And the reply contains "No live agent process was found for this session."
    And the reply does not contain "pid: 0"
    And the cluster was never called

  Scenario: Status reports a failed listing as unknown rather than absent
    Given the bridge is running
    And the bridge recorded a session whose listing failed
    When the operator sends "/status"
    Then the reply contains "state: unknown"
    And the reply contains "CLI timed out"
    And the reply contains "unknown, not absent"
    And the reply does not contain "No live agent process was found"
    And the cluster was never called

  Scenario: Sessions reports an empty history honestly
    Given the bridge is running
    When the operator sends "/sessions"
    Then the reply is "No agent session has been launched by this bridge yet."
    And the cluster was never called

  Scenario: An unknown command lists the available commands
    Given the bridge is running
    When the operator sends "/frobnicate"
    Then the reply is "Unknown command `/frobnicate`. Send /help to list the commands."
    And the cluster was never called
    And the agent received nothing


  Scenario: A bare slash shows usage
    Given the bridge is running
    When the operator sends "/"
    Then the reply is "A bare `/` is not a command. Send /help to list the commands."
    And the cluster was never called
    And the agent received nothing

  Scenario: A missing argument reports the usage
    Given the bridge is running
    When the operator sends "/info"
    Then the reply is "Usage: /info <session>"
    And the cluster was never called

  Scenario: Shell metacharacters stay literal in argv
    Given the bridge is running
    And the cluster answers "send" with "queued"
    When the operator sends "/send ep-1 wa-1 hello; rm -rf /"
    Then the reply is "queued"
    And the last cluster call was "send|ep-1|wa-1|hello; rm -rf /"

  Scenario: A non-zero exit is reported as a failure
    Given the bridge is running
    And the cluster fails "list" with exit code 2 and error "boom"
    When the operator sends "/list"
    Then the reply is "/list failed: boom"

  Scenario: A timeout is reported as a failure
    Given the bridge is running with a cluster timeout of 0.3 seconds
    And the cluster stalls "list" for 3 seconds
    When the operator sends "/list"
    Then the reply is "/list failed: cluster CLI did not answer within 0.3s"

  Scenario: A missing binary is reported as a failure
    Given the bridge is running without a cluster CLI
    When the operator sends "/list"
    Then the reply is "/list failed: cluster CLI not found at /nonexistent/cluster-cli"

  Scenario: Empty output is reported instead of a blank reply
    Given the bridge is running
    And the cluster answers "list" with no output
    When the operator sends "/list"
    Then the reply is "/list returned no output."

  Scenario: A malformed listing is reported as a failure
    Given the bridge is running
    And the cluster answers "list" with 4000 characters of output
    When the operator sends "/list"
    Then the reply starts with "/list failed: cluster returned invalid JSON"

  Scenario: Exit command is delivered verbatim to the agent
    Given the bridge is running
    When the operator sends "/exit"
    Then the agent receives exactly "/exit"
    And the cluster was never called

  Scenario: Who reports the machine and the role without calling the cluster
    Given the bridge is running
    When the operator sends "/who"
    Then the reply contains "host: "
    And the reply contains "ip: "
    And the reply contains "os: "
    And the reply contains "role: "
    And the cluster was never called
    And the agent received nothing

  Scenario: Who reads the role from the failover configuration
    Given the failover env file names the role "secondary"
    And the bridge is running
    When the operator sends "/who"
    Then the reply contains "role: secondary"
    And the reply does not contain "role: primary"
    And the cluster was never called

  Scenario: Who never echoes the failover secret
    Given the failover env file names the role "primary"
    And the bridge is running
    When the operator sends "/who"
    Then the reply contains "role: primary"
    And the reply does not contain "bdd-failover-secret"
    And the cluster was never called

  Scenario: Who reports a missing role file as not reported
    Given the bridge is running
    When the operator sends "/who"
    Then the reply contains "role: not reported"
    And the reply does not contain "role: primary"
    And the cluster was never called

  Scenario: Who rejects an argument
    Given the bridge is running
    When the operator sends "/who extra"
    Then the reply is "Usage: /who"
    And the cluster was never called

  Scenario: Load reports this machine without calling the cluster
    Given the bridge is running
    When the operator sends "/load"
    Then the reply starts with "host load"
    And the reply contains "load: "
    And the reply contains "cores: "
    And the reply contains "memory: "
    And the reply contains "disk /: "
    And the cluster was never called
    And the agent received nothing

  Scenario: Load rejects an argument
    Given the bridge is running
    When the operator sends "/load extra"
    Then the reply is "Usage: /load"
    And the cluster was never called
