---
maintainer: AI
author: DawsonLin
workspace: /work/topsailai-weixin/workspace
ProjectFolder: /work/topsailai-weixin
ProjectRootFolder: /work
ProjectCode: TOPSAILAI
programming_language: python
---

# WeChat iLink Bot ↔ TopsailAI Agent Bridge

Chat with a TopsailAI agent inside WeChat. You message the bot, the agent
answers in the same conversation.

To deploy this bridge on a host and operate it afterwards, read
`docs/Deployment.md`. This README explains why it is built this way; that
document explains what to type.

## Scope: chat only

This bridge is a **conversation channel**, not a WeChat assistant.

- The agent **does** answer you inside WeChat.
- The agent **does not** get `weixin_tool-send` or `weixin_tool-recent`, so it
  cannot read or answer other people's WeChat conversations on your behalf.

The service publishes only `plugin_weixin/`, and only `weixin_chat.py` enables
itself. That module exposes one action with no recipient, so the agent can answer
the conversation that is already waiting and nothing else. `weixin_tool.py` stays
disabled, so `weixin_tool-send` and `weixin_tool-recent` are never registered. The
reply hook still talks to the bridge socket directly, so the conversation works
even when no tool is registered.

## What this is, and what it is not

The iLink Bot API binds a **bot identity** to your WeChat account by QR scan.
The bot shows up in WeChat as a contact. People message the bot, and the bot
answers.

It is **not** account takeover. It cannot read your friend conversations, and it
cannot send messages as you.

## Three parts

A tool is a function the model decides to call. It does not wake the agent when
a message arrives, so inbound delivery is a separate process.

| Part | Direction | Runs as |
|---|---|---|
| `listener/weixin_listener.py` | WeChat → agent | standalone long-running process |
| `hooks/weixin_reply.py` | agent → WeChat | post-final-answer hook |
| `plugin_weixin/weixin_tool.py` | agent → WeChat | optional, **not used in chat mode** |

The listener is the **single owner** of the bot token and the long-poll cursor.
The hook talks to it over a local Unix socket, so two processes never compete
for the same cursor.

## Quick start

Dependencies are managed by **uv**. There is no virtualenv to create by hand.

```bash
cd /work/topsailai-weixin

# 1. Log in once by QR scan
./scripts/login.sh

# 2. Install the resident service (once, as root)
sudo ./scripts/install-service.sh

# 3. Check the service and its agent session
./scripts/attach.sh
```

`login.sh` draws a scannable QR code directly in the terminal, so you can point
your phone at the screen. The login URL is printed underneath as a fallback for
terminals that cannot render block characters or that wrap the drawing.

`install-service.sh` installs `topsailai-weixin.service`, enables it at boot, and
starts it. From then on the listener is a resident process: it survives a reboot,
is restarted automatically if it crashes, and owns the agent lifecycle.

## One agent session, identified by the CLI

The listener does not choose a session id. It asks the public CLI to launch an
agent and keeps whatever `wa-*` identifier the CLI generates, recording it in
`.state/agent.target.json` together with the actual agent PID and the process
generation reported by the listing.

When a WeChat message arrives the listener:

1. reuses the recorded target if the workspace listing still reports it;
2. otherwise launches a new agent through `topsailai workspace agent`;
3. resolves the real agent PID from `topsailai workspace list --include-runtime`,
   because the PID returned by the launch is the launcher, not the agent;
4. delivers the message with `topsailai runtime send --stdin`.

Readiness is judged from the listing row alone. A live chats agent reports
`status: input` or `run` with a positive PID and `completed: false`; a dead one
has no row at all. The runtime probe is not a readiness signal: a healthy agent
of this driver reports `state: unavailable` with `endpoint_missing` because no
control socket is created, yet `runtime send` still succeeds.

The bridge never reads a pipe path, never inspects `/proc`, and never signals a
TopsailAI process directly. Session identity, process trees, and transport belong
to TopsailAI and are reached only through the public CLI.

## Stopping the agent

The listener asks the agent to leave only on an **explicit stop**. A restart
preserves it, because the agent holds the session the operator is talking to.

systemd sends the same SIGTERM for `systemctl restart` and `systemctl stop`, so
the signal cannot say which one the operator meant. The listener therefore
decides from intent, not from the signal:

| Trigger | Agent | Why |
|---|---|---|
| SIGTERM with no stop marker | preserved | restart, crash recovery, `install-service.sh`, a failover stand-down |
| SIGTERM with a stop marker | asked to leave | `scripts/stop.sh` wrote the marker first |
| SIGINT | asked to leave | a human at a terminal pressing Ctrl-C |

Asking is not killing. The CLI refuses a graceful exit while the agent is
mid-turn, and that refusal is an answer about the agent's state rather than a
failure of the command, so the listener leaves the agent running and keeps the
target record. A signal is sent only after a graceful request was delivered and
the agent then failed to leave. A failover stand-down therefore releases the bot
token and the getupdates cursor without ever destroying work in progress.

Preserving the agent needs no extra work: the target record stays, and the next
start adopts the live process for that session, including a replacement
generation. The marker is consumed when it is read, and a marker older than the
running listener is discarded instead of honoured, so a marker left behind by a
killed run cannot stop the agent of a later restart.

Use `scripts/stop.sh` to stop the service and ask the agent to leave:

```bash
sudo ./scripts/stop.sh
```

Running `systemctl stop` directly leaves the agent running. That is deliberate:
the agent is the valuable state, and a restart must never destroy it.

When the agent is stopped, the listener asks it to leave on its own first, and
signals it only when that is not possible:

```bash
topsailai workspace kill <session_id> -g <process_generation> --graceful --json
topsailai workspace kill <session_id> -g <process_generation> --json
```

`-g` is mandatory in both forms. It is the process generation reported by
`topsailai workspace list --json`, and it is the only thing that distinguishes
the recorded process from a later process that reused the same session id. A
mismatched generation is rejected with `generation_mismatch` and the live process
is left alone, which is exactly what a stale record must do.

The graceful form is a preference, never a substitute for confirmation. The CLI
refuses it unless the session lock is idle and the agent is waiting for input, so
a busy agent is rejected with `graceful_agent_not_waiting` instead of being
interrupted mid-turn. When it is accepted, `delivery_state: pipe_written` means
the `/exit` line reached the input pipe, not that the process left. The listener
therefore confirms the exit by polling the listing until the exact target stops
being reported, bounded by `TOPSAILAI_WEIXIN_GRACEFUL_WAIT_S` (default 10
seconds). A refusal, a delivery failure, a failed listing query, or a timeout all
fall back to the signal form.

The signal form returns `delivery_state: signal_sent`: SIGTERM was submitted
after re-verifying the identity, but exit is not confirmed. The listener treats
`signal_sent` as success, treats `target_not_alive` and `target_not_found` as
"already stopped", and logs any other outcome while keeping the record so a later
shutdown can retry. A failed stop never blocks the rest of shutdown.

The service runs with `KillMode=process`, not `control-group`. systemd sends
SIGTERM to every process in the service cgroup for both `restart` and `stop`, so
`control-group` killed the agent on every restart. The agent is launched with
`start_new_session`, which puts it in its own session and process group: it is a
cgroup member but not a child of the listener. With `KillMode=process` only the
main process is signalled, so `uv` forwards SIGTERM to the listener, the listener
shuts down gracefully, and the agent survives. The next start adopts it from the
target record, so a restart keeps the session the operator is talking to.

The agent is asked to leave only by an explicit intent: SIGINT from a human at a
terminal, or the marker written by `scripts/stop.sh` before `systemctl stop`. Even
then it is only asked: a mid-task agent refuses and is left running.

## Progress in WeChat

The service runs under systemd, so its terminal is not visible. Every stage is
echoed into the WeChat conversation that sent the message:

| Stage | Text shown in WeChat |
|---|---|
| message accepted | `ℹ️ Message received.` |
| agent start begins | `ℹ️ Starting the agent.` |
| agent start succeeded | `ℹ️ Agent launch submitted for <session>.` |
| agent start failed | `ℹ️ Agent start failed: <reason>` |
| agent died | `ℹ️ Agent exited; starting a replacement.` |
| restart suppressed | `ℹ️ Agent was started recently; retrying shortly.` |
| waiting for readiness | `ℹ️ Waiting for the agent to become ready.` |
| agent ready | `ℹ️ Agent is ready.` |
| readiness timed out | `ℹ️ Agent is not ready; the message remains queued.` |
| agent mid-turn | `ℹ️ Agent is busy; the message remains queued.` |
| delivery succeeded | `ℹ️ Message delivered to the agent.` |
| delivery failed | `ℹ️ Message delivery failed: <reason>` |
| non-allowlisted sender | `ℹ️ Message ignored because the sender is not allowlisted.` |
| queue full | `ℹ️ Message dropped because the delivery queue is full.` |
| short message refused | `ℹ️ Message rejected: it was too short to be a real request. Please send a complete sentence.` |
| blocked text refused | `ℹ️ Message rejected: it looks like a command, not a request. Please describe what you want done.` |

Every status line starts with `ℹ️ ` so it is distinguishable from the
agent's own answer, which is sent verbatim and never prefixed. The marker is
defined once in `listener/progress.py` and once in `hooks/weixin_notice.py`,
because the hook runs in a separate process and cannot import the listener.

Status messages go through their own bounded queue and a single sender task, so a
slow WeChat call never stalls the long poll. A failed status message is logged and
swallowed: a status report is a courtesy, never a delivery guarantee. Consecutive
duplicates are skipped so a busy agent does not produce a wall of identical lines.

Set `TOPSAILAI_WEIXIN_PROGRESS=0` to keep the conversation quiet.

## Who may talk to the agent

`TOPSAILAI_WEIXIN_ALLOWED_USERS` is a comma-separated list of WeChat user ids.
An empty value accepts every user who messages the bot, so anyone who finds the
bot can drive the agent. The shipped `config/weixin.env` therefore leaves it
empty and expects the operator to set it on the host that runs the service.

The value is the inbound `from_user_id`, which is the sender, not the bot's own
`userId` from `credentials.json`. The listener log records it on every delivery:

```text
delivered 10 bytes from <sender-id> to <session>/<pid>
```

Add more ids separated by commas to let other people in. A sender that is not
listed is dropped before the message reaches the agent, and the conversation
receives `ℹ️ Message ignored because the sender is not allowlisted.`

## Refusing accidental short messages

A message that is only one character or one word is almost always a mistyped
send. It costs a full agent turn and produces an answer to a question nobody
asked, so the listener refuses it and replies with the status line above. The
message is never queued, never recorded as recent, and never reaches the agent.

The rule is narrow on purpose, because several legitimate inputs are short:

| Input | Delivered? | Why |
|---|---|---|
| `/status`, or a bare `/` | yes | The dispatcher answers it before the rule runs |
| a confirmation code | yes | It gates a destructive action and must stay confirmable |
| `y`, `n`, `是`, `好` | yes | The agent's own yes/no prompt reads these |
| `1`, `2` | yes | A numeric menu choice |
| a single emoji | yes | A deliberate acknowledgement |
| `v1.2`, `a/b`, `#42` | yes | Digits, punctuation, or symbols mean it is deliberate |
| `谢谢`, `你好` | yes | Chinese has no spaces, so two characters is a complete word |
| `好` alone as a sentence | yes | It is a control token, so the exemption wins over the length rule |
| `ok`, `hello` | no | One word of a space-delimited language |
| `嗯` | no | One character, and not a control token |

Set `TOPSAILAI_WEIXIN_SHORT_MESSAGE_GUARD=0` to deliver every message exactly as
before, and `TOPSAILAI_WEIXIN_SHORT_MESSAGE_REPLY` to change the refusal wording.
A refusal is logged by sender, length, and classification, never by text.

## Refusing configured blocked texts

A message whose whole content is a bare shell word such as `cd`, `ls`, `list`, or
`lb` is also an accidental send, so the listener refuses it and replies with the
blocked-text status line above. The list is configuration, not code:

```shell
TOPSAILAI_WEIXIN_BLOCKED_TEXTS="cd,ls,list,lb"
TOPSAILAI_WEIXIN_BLOCKED_TEXT_REPLY=""
```

The comparison is **exact**, after trimming surrounding whitespace and folding
case. It is never a substring search, so a real request is never swallowed:

| Input | Delivered? | Why |
|---|---|---|
| `cd` | no | The whole message is a configured blocked text |
| `CD`, `  ls  ` | no | Trimming and case folding happen before the comparison |
| `cd /tmp` | yes | The message is more than the bare word |
| `ls -la`, `list all files` | yes | Same reason: exact match only |
| `please run cd in the shell` | yes | A sentence that merely mentions the word |
| `/cd`, `/ls`, `/list` | yes | A `/`-prefixed message is a command and is never matched |
| `y`, `好` | yes | The control-answer check runs before the blocked list |

A message starting with `/` is never matched by this rule, because a command is
answered by the dispatcher and this rule is unrelated to commands. The exclusion
is enforced inside the predicate itself as well as by the dispatcher running
first, so the rule holds regardless of call order.

An empty `TOPSAILAI_WEIXIN_BLOCKED_TEXTS` falls back to the default list rather
than disabling the rule, because an unset and a deliberately emptied value are
indistinguishable and silently disabling a guard is the worse mistake. To deliver
everything, set `TOPSAILAI_WEIXIN_SHORT_MESSAGE_GUARD=0`. A refusal is logged by
sender, classification, length, and kind, never by text.

## Slash commands in WeChat

A message whose first non-space character is `/` is a **command**, not agent
input. The listener answers it itself or runs one Agent Cluster CLI subcommand,
and the text never reaches the agent. Anything else is delivered exactly as
before, so ordinary conversation is unchanged.

| Command | Runs | Meaning |
|---|---|---|
| `/help` | bridge | List the commands below |
| `/list` | `list` | Cluster sessions as a compact table |
| `/endpoints` | `endpoints` | Endpoint connection state and observation time |
| `/info <session>` | `info` | One session's detail |
| `/messages <endpoint> <session>` | `messages` | Recent messages, bounded length |
| `/logs <endpoint> <session>` | `logs` | Recent log lines, bounded count |
| `/send <endpoint> <session> <text>` | `send` | Send text into a session |
| `/interrupt <endpoint> <session>` | `interrupt soft` | Soft interrupt only |
| `/resume <endpoint> <session>` | `resume` | Resume a stopped session |
| `/result <command-id>` | `status` | Durable result of a submitted command |
| `/status` | bridge | State of the agent **this listener** launched |
| `/sessions` | bridge | The most recent sessions this bridge launched, newest first |
| `/stop <session>` | `stop` | Destructive: needs a confirmation code |
| `/clean <session>` | `clean` | Destructive: needs a confirmation code |
| `/confirm <code>` | bridge | Confirm a pending destructive command |

`/exec` and `/start` are deliberately absent: neither is recoverable from a chat
message.

### An unknown command is an error

`/nonsense` answers exactly this, and **nothing is delivered to the agent**:

```text
Unknown command `/nonsense`. Send /help to list the commands.
```

A bare `/` is refused the same way, with this text in place of the first
sentence:

```text
A bare `/` is not a command. Send /help to list the commands.
```

This is the operator's explicit requirement: a mistyped command must never be
read by the agent as prose, because the agent would then answer it as a question
and the operator would not know the command never ran.

### A path that looks like a command

Only a **leading** `/` counts. `please run /list` is ordinary text and reaches
the agent, because the slash is not the first character. A message that starts
with an absolute path, such as `/work/topsailai-weixin/README.md`, is therefore
treated as a command and refused as unknown. Send it with a leading word, or
prefix it with a space-free sentence, when the intent is to discuss a path.

### Destructive commands take two messages

`/stop` and `/clean` destroy something, so the first message runs **nothing**. It
resolves the exact target, prints it, and mints a short code:

```text
/stop is waiting for confirmation. Nothing has run yet.
session: worker
endpoint: ep1
resource: sess-1
generation: gen-7
code: ynwb3m
Send /confirm ynwb3m within 120s to run it.
```

Send `/confirm <code>`, or just the code, to run it. The code is bound to the
sender, the action, and the resolved target, so it cannot be reused for a
different session or by a different person, and it dies after
`TOPSAILAI_WEIXIN_CLUSTER_CONFIRM_TTL_S`. One code is pending per conversation, so
a second `/stop` replaces the first.

Success is read from the receipt, never from the exit code. `stop --yes --json`
on a nonexistent target exits 0 while the receipt says `status: rejected` with
`error_code: target_not_found`, so the reply says `/stop NOT done` and names the
reason.

### `/status` is about this listener's own agent

`/status` reports the session **this bridge launched**, taken from its own
record, and never an arbitrary cluster session. It shows the session name, the
provider session id, the state, the workspace, and the last observation time,
then what the agent has consumed and is doing.

The reply is grouped into sections, because a chat window is read on a phone and
WeChat renders a proportional font, so padded columns do not line up:

| Section | Answers |
| --- | --- |
| `identity` | which session, which workspace, which model, when it started |
| `liveness` | state, pid, last observation time, freshness |
| `tokens` | total, prompt, completion, cached, cache hit rate, largest prompt |
| `activity` | turns, LLM requests, tool calls, tool time, first-byte average, peak rate |
| `problems` | only the counters that are above zero, or `none` |
| `messages` | live message flow, tool inventory, model limits |

A count of 1000 or more is abbreviated with one decimal and a `K`, `M`, or `B`
suffix, so `128000` renders `128K`. The rule is fixed in one place and shared
with `/sessions`, so the same number never renders two ways in one conversation.

A value the source did not report is named `not reported`, never rendered as
zero, because zero is a real measurement. The runtime block exists only while the
process is alive, so a stopped session shows its persisted counters plus an
explicit "no live process" line instead of a zero-filled runtime block.

A failed or malformed observation is reported as **unknown**, not as absent: a
query that did not answer is not evidence that no agent is running. An old
observation is reported as **stale** with its timestamp, so a frozen reading is
never mistaken for a live one.

The listing is the only liveness authority. Only after the listing has proved
absence does the bridge make one further call, `session info --include-runtime`,
to read the counters that survive the process. A failure of that second call is
reported beside the counters and never changes the verdict.

### `/sessions` remembers what `/status` forgets

`/status` describes one session, the latest one, and its record is deleted as
soon as that session is gone. `/sessions` answers the different question: which
sessions did this bridge launch recently. It reads a separate bounded file,
`.state/agent.sessions.json`, that keeps the five most recent sessions newest
first, so a stopped session stays visible after its target record is removed.

A session is recorded twice in its life: once when the launch is submitted, when
only the identifier is known, and again when the exact process is resolved. The
second observation updates the first entry instead of adding a duplicate, so the
session id is the identity. A broken history file is logged and treated as empty,
because history is an observation and must never fail a launch that succeeded.

### How a command is executed

The cluster CLI is invoked with an argv array and `shell=False`, so shell
metacharacters in a chat message stay literal data. Output is capped at 3500
characters with an explicit `... [output truncated]` marker, below the bridge's
8000-character refusal limit. A timeout kills the whole process group, so a
wrapper's real work cannot survive as an orphan.

The allowlist is checked **before** dispatch. If it ran after, any stranger who
found the bot could run `/stop` against a live session.

## Input notice in WeChat

The agent waits for the next message on its session input, and that prompt is
invisible under systemd. Two hooks forward it to WeChat, because TopsailAI reads
a normal message and a yes/no confirmation through different helpers:

| Hook | Fires | Prompt source |
|---|---|---|
| `TOPSAILAI_HOOK_SCRIPTS_BEFORE_INPUT_MESSAGE` | once per complete message, immediately before the read | `TOPSAILAI_INPUT_TIPS` |
| `TOPSAILAI_HOOK_SCRIPTS_BEFORE_INPUT_YES` | once per yes/no confirmation attempt | `TOPSAILAI_INPUT_TIPS` |

Both bindings reuse `hooks/weixin_notice.py`. The script is stdlib-only and reads
the prompt from the environment, so one script serves both checkpoints.

Two rules keep it safe:

- the notice **peeks** at the pending conversation instead of consuming it, so
  the final answer still reaches the right person;
- every error is logged and the hook exits 0, because a notice is an
  observation, never a delivery guarantee.

The notice is skipped when no WeChat conversation is waiting, so a turn started
from a terminal messages nobody. Every real call site passes an empty prompt, so
a blank value falls back to `ℹ️ Agent is waiting for your input.` A
non-empty prompt is prefixed with the same marker, so a notice is never mistaken
for the agent's answer.

## Three folders, and which one is which

Three different folders are involved, and they are easy to confuse. Only the
first one is where the agent actually runs.

| Folder | Path | What it is |
|---|---|---|
| Agent workspace | `/work/topsailai-weixin/workspace` | The agent's working directory. Its `.topsailai/settings.yaml` lives here, so this is the folder the agent reads and writes while it answers you. |
| Project folder | `/work/topsailai-weixin` | This bridge's own code: `listener/`, `hooks/`, `scripts/`, `deploy/`, `docs/`, `tests/`. The listener runs here. |
| Repository root | `/work` | The git root. `/work` is a symlink to `/opt/git/ai/lindongsen/work`, a shared repository that other agents also commit to. |

The distinction matters because the two processes start in different places:

- The **listener** starts in the project folder, so `listener/weixin_listener.py`
  and `config/weixin.env` resolve relative to it.
- The **agent** starts in the agent workspace, so it never sees this project's
  source tree and cannot accidentally edit the bridge's own code.

That separation is deliberate. The agent is a conversation partner, not a
maintainer of this bridge.

## Default workspace

The agent runs in the `workspace/` folder beside the scripts, not in whatever
directory you happen to be in. The path is derived from the script's own location:

```bash
PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORKSPACE="${TOPSAILAI_WEIXIN_WORKSPACE:-${PROJECT_DIR}/workspace}"
```

So the default is `/work/topsailai-weixin/workspace` no matter where you run the
script from, and `TOPSAILAI_WEIXIN_WORKSPACE` still overrides it. The folder is
created when missing.

## Scripts

| Script | Purpose |
|---|---|
| `scripts/login.sh` | QR login once, drawn in the terminal; `--force` ignores a stored token |
| `scripts/install-service.sh` | install, enable and start the systemd service (run as root) |
| `scripts/attach.sh` | report service state, recorded session, agent pid, listing row, recent log |
| `scripts/start.sh` | start the service if it is stopped, then show its state |
| `scripts/stop.sh` | stop the service **and** its agent; a plain `systemctl stop` keeps the agent |
| `scripts/test.sh` | run the test suite |

`start.sh` no longer launches a foreground listener. It delegates to systemd,
because a second listener would compete for the same getupdates cursor.

## Sending a message from a shell

`workspace/cli/weixin_send.py` is the general-purpose sender. Every other send
path in this project belongs to an agent turn:
`plugin_weixin/weixin_tool.py` exposes `send` as a plugin tool,
`plugin_weixin/weixin_chat.py` can address only the waiting conversation, the two
hook scripts fire on agent events, and
`workspace/cli/cluster_state_notifier.py` hard-wires its send to a
`running -> waiting_input` transition. This script is the one an operator can
call directly.

```bash
python3 workspace/cli/weixin_send.py status
python3 workspace/cli/weixin_send.py recent --limit 5
python3 workspace/cli/weixin_send.py send "build finished"
python3 workspace/cli/weixin_send.py send --to o9cq...@im.wechat "build finished"
echo "multi line" | python3 workspace/cli/weixin_send.py send
python3 workspace/cli/weixin_send.py send --file report.txt
```

Without `--to` the message goes to the conversation that is waiting, which is
the only recipient WeChat allows without a fresh inbound message; the bridge
prefixes it with a reply marker. With `--to` the user must have messaged the bot
recently, because the reply needs that conversation's context token. Text above
8000 characters is refused rather than truncated.

Exit codes: `0` accepted, `1` refused or the call failed, `2` usage or
configuration problem, `3` nothing was sent because no conversation is waiting.

The script reuses `plugin_weixin/weixin_bridge.py` for socket resolution, timeout
handling and failure wording, so the protocol has one implementation. It derives
the state directory from its own location, so no environment variable is needed
when it runs from inside the project tree; `TOPSAILAI_WEIXIN_STATE_DIR`,
`TOPSAILAI_WEIXIN_BRIDGE_SOCKET` and `TOPSAILAI_WEIXIN_TIMEOUT_MS` still
override it.

## What the service sets

```bash
TOPSAILAI_INPUT_PIPE_ENABLED=1
TOPSAILAI_CHAT_MULTI_LINE=1
TOPSAILAI_HOOK_SCRIPTS_POST_FINAL_ANSWER=".../hooks/weixin_reply.py timeout=20 env_keys=..."
TOPSAILAI_HOOK_SCRIPTS_BEFORE_INPUT_MESSAGE=".../hooks/weixin_notice.py timeout=10 env_keys=..."
TOPSAILAI_HOOK_SCRIPTS_BEFORE_INPUT_YES=".../hooks/weixin_notice.py timeout=10 env_keys=..."
```

The input pipe is required, because `topsailai runtime send` writes through it.
Multi-line mode is required, because the agent otherwise reads a single line and
would silently truncate a multi-line WeChat message to its first line. The reply
hook is required, or the agent's answer never leaves the terminal. The two notice
hooks tell the operator in WeChat which input the agent is waiting for, because
the service terminal is not visible.

Each hook value contains spaces, so it **must** be quoted in the unit file:

```ini
Environment="TOPSAILAI_HOOK_SCRIPTS_POST_FINAL_ANSWER=... timeout=20 env_keys=..."
```

An unquoted value is split by systemd into three separate variables, so the hook
receives no `env_keys` and cannot reach the bridge socket. The reply then never
arrives, and nothing in the log says why. `tests/unit/test_config_and_log.py`
asserts that every hook line stays quoted and keeps its complete `env_keys`.

## Install details

`pyproject.toml` pins `weixin-bot-sdk==0.2.0`. The import name is `weixin_bot`,
not `weixin_bot_sdk`. The package is a community port, not published by
Tencent, so the version is pinned and every protocol call is isolated in
`listener/weixin_adapter.py`.

Credentials are written to `$TOPSAILAI_WEIXIN_STATE_DIR/credentials.json` with
mode `0600`. A session expiry (`ret: -14`) cannot be refreshed; run
`./scripts/login.sh --force` and scan again.

`config/weixin.env` is **sourced by bash inside `ExecStart`**, not loaded through
systemd's `EnvironmentFile`. Every value in that file uses `${VAR:-default}` so an
operator export wins over the default, and `EnvironmentFile` does not expand shell
syntax: it passed the literal text `${TOPSAILAI_WEIXIN_BASE_URL:-}` as the value,
which produced a garbage base URL and crashed the listener on startup. Keep the
`${VAR:-default}` form and keep the bash wrapper; changing either one breaks the
other.

## Two hard limits

**No proactive messages.** WeChat routes a reply with a per-conversation
`context_token` that only an inbound message provides. Someone who has never
messaged the bot cannot be contacted. A mid-turn reply is not an exception: it
reaches only the conversation that is already waiting, which is why the tool
takes no recipient.

**Text is chunked at 2000 characters.** Long answers are split automatically.

## Reply routing

The hook runs after **every** final answer, including turns started from a
terminal. Blindly replying would spam the last WeChat user, so the listener
records which conversation is waiting and the bridge consumes that marker
atomically. A turn WeChat did not start sends nothing.

## Answering mid-task

A final answer only exists once a turn ends. When you ask something while a task
is still running, the agent can call `weixin_chat-reply` to send one message into
the waiting conversation and then keep working. The turn does not end, and the
final answer is still delivered separately when it does.

The tool peeks at the pending marker instead of consuming it, so the final answer
still has a recipient. With no conversation waiting, it sends nothing and says
so. Text above 8000 characters is refused rather than truncated.

## Bounded retention

Nothing grows without limit:

- recent messages: 200, oldest dropped
- context tokens: 200, least recently used evicted
- listener log: rotated at 5 MB, 3 backups kept, every deletion logged
- progress queue: 50 pending reports, oldest dropped

## Troubleshooting

| Symptom | Cause |
|---|---|
| `not logged in yet` | run `./scripts/login.sh` first |
| `bridge is not running` | the service is not started: `systemctl status topsailai-weixin` |
| `ret: -14` in the log | session expired, run `./scripts/login.sh --force` |
| reply never arrives | hook script is not executable, the input pipe is disabled, or the hook value is unquoted in the unit file |
| `Permission denied` exit 126 | `chmod 0755 hooks/weixin_reply.py` |
| `another weixin listener already holds` | a second listener was started; stop it and use the service |
| agent never becomes ready | run `topsailai workspace list -s <session> --json --include-runtime`; a missing row means the launch failed |
| `ℹ️ Agent is not ready; the message remains queued.` | no listing row appeared within `TOPSAILAI_WEIXIN_PIPE_WAIT_S` |
| `generation_mismatch` in the log | the recorded target was replaced; the stale record is dropped and a new agent is launched |
| `systemctl show topsailai-weixin -p Environment` shows `timeout=` or `env_keys=` as separate variables | a hook value lost its quotes in the unit file |

## Tests

```bash
./scripts/test.sh
```
