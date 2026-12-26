---
name: topsailai-weixin
author: DawsonLin
description: |
  Skill for the topsailai-weixin bridge: the local Unix-socket service that
  connects a WeChat iLink bot to one TopsailAI agent.

  Trigger this skill whenever the task is about moving a message between WeChat
  and an agent through this project: sending text or media to a WeChat
  conversation, injecting a message into a running agent, feeding a synthetic
  inbound message into the listener, or choosing which of the eleven bridge
  actions a caller needs.

  Typical intents that should route here:
  - "send a WeChat message to the operator" / "reply to the waiting conversation"
  - "inject a message into the running agent" / "btw inject"
  - "feed a synthetic inbound message" / "wake the agent from a scheduled task"
  - "which bridge action sends to WeChat and which one reaches the agent"
  - "why did the send fail with no conversation with ..."
  - "why was the btw injection refused"
  - "does inject_inbound start an agent"

  The one distinction this skill exists for: `send` pushes text OUT to WeChat,
  `inject_btw` pushes text INTO a process that already exists and never starts
  one, and `inject_inbound` pushes text IN through the listener's own intake,
  which starts an agent only later, in the delivery worker, and only when the
  public listing confirms none is running.
---

# topsailai-weixin

## The bridge in one paragraph

The listener owns a Unix socket. Every client — a tool module, a hook, an
operator script — writes one JSON line and reads one JSON line back. The shared
client is `plugin_weixin/weixin_bridge.py` (socket resolution, timeout, failure
wording); the server is `listener/bridge_server.py`.

A request is `{"action": "<name>", ...}`. A reply is `{"ok": true, ...}` or
`{"ok": false, "error": "<reason>"}`. The dispatch table is
`listener/bridge_server.py:246-269`; an unknown action answers
`unknown action: '<name>'`.

## The three delivery paths

These are the three actions that move a message rather than report state. They
differ in direction, in who receives the message, and — most importantly — in
whether an agent process may be started.

### `send` — out to the operator's WeChat

| | |
|---|---|
| Direction | bridge → WeChat |
| Target | the `to` user id, which must already have a cached context token |
| Starts an agent | no; it never touches the agent |
| Handler | `listener/bridge_server.py:271` `_action_send` |
| Callers | `plugin_weixin/weixin_tool.py:62`, `scripts/weixin_send.py:295`, `hooks/weixin_summary_notify.py:366`, `hooks/weixin_tool_notify.py:742` |

Semantics:

- `to` and `text` are both required non-empty strings (`:283-286`); `text` above
  `MAX_TEXT_CHARS = 8000` (`:28`) is refused rather than truncated (`:287-291`).
- The recipient must have a cached context token. When
  `context_token_for(user_id)` is empty the action refuses with
  `no conversation with <user_id>; WeChat only allows a reply after that user
  messages the bot` (`:294-301`). WeChat only accepts a reply inside a
  conversation the user opened, so a cold user id cannot be messaged.
- The send goes through `deliver_or_cache` (`:304`), so a transient transport
  failure is kept in the bounded failed-reply cache and resent on recovery
  instead of being lost.
- Success is `{"ok": true}` (`:309`); a raised send error becomes
  `{"ok": false, "error": "send failed: ..."}` (`:305-307`).

### `inject_btw` — into a running agent, never launching

| | |
|---|---|
| Direction | bridge → agent |
| Target | the latest recorded session (`agent.target.json`), not a hardcoded manager |
| Starts an agent | **never** |
| Handler | `listener/bridge_server.py:808` `_action_inject_btw` |
| Callers | `listener/weixin_listener.py:665` (cluster state watcher report); external producers call the socket directly — no in-repo script does today |

Semantics:

- `text` is required (`:842-849`). An optional `session_id` naming the
  producer's own session is refused when it is in
  `TOPSAILAI_WEIXIN_BRIDGE_EXCLUDE_SESSION_IDS` (`:851-860`).
- The bridge validates and forwards only; target resolution, the launch
  decision and the `runtime btw` call stay in the CLI-agent layer:
  `listener/weixin_listener.py:590` `_inject_btw` →
  `listener/topsailai_cli_agent.py:818` `deliver_btw`.
- `deliver_btw` refuses in four cases, each returning `False` and logging the
  reason:
  - no recorded target — `btw injection refused: no recorded agent target; the
    bridge never launches an agent for injection` (`:850-855`);
  - the observation is uncertain (`:858-864`);
  - the listing confirms no running process — `btw injection refused: no
    running process for <session>` (`:865-866`);
  - the sender is the target — `btw injection refused: self-to-self loop
    detected` (`:882-887`).
- A refusal is not an error at the bridge: `queued` false answers
  `{"ok": true, "injected": false, "reason": "no live agent process to inject
  into"}` (`:875-880`). A queued message answers
  `{"ok": true, "injected": true}` (`:881`).
- Delivery itself is `_deliver_by_injection` (`listener/topsailai_cli_agent.py:889`,
  defined at `:987`).

### `inject_inbound` — into the listener's inbound intake

| | |
|---|---|
| Direction | bridge → listener intake → (later) agent |
| Target | the `user_id` the message is attributed to |
| Starts an agent | not at injection time; the delivery worker may launch one later, under conditions |
| Handler | `listener/bridge_server.py:753` `_action_inject_inbound` |
| Callers | `scripts/weixin_inject.py:211` |

Semantics:

- `user_id` and `text` are required; `kind` defaults to `text` (`:779-793`).
- The bridge hands the message to the listener's own intake rather than queueing
  it itself: `listener/weixin_listener.py:561` `_inject_inbound` builds
  `InboundMessage(context_token="")` (`:580-586`) and awaits
  `_handle_inbound` (`:588`). That is deliberate — a second, weaker path into
  the agent would skip the gates below.
- `_handle_inbound` (`:667`) only filters and enqueues, in this order:
  allowlist (`:681`) → single-special-character guard (`:693`) →
  `remember_context` (`:704`) → command dispatch (`:709`) → short-message guard
  (`:723`) → `add_recent` (`:730`) → queue-full check (`:739`) →
  `_pending.append` (`:748`) → `mark_pending_reply` (`:750`).
- No agent liveness check happens at injection time. It happens in the delivery
  worker: `_deliver_forever` (`:436`) → `supervisor.deliver(text)` (`:460`) →
  `listener/topsailai_cli_agent.py:785` `deliver` → `_ensure_target` (`:679`) →
  `_observe_session` (`:522`, which runs `workspace list --include-runtime`).
  Only a successful listing that confirms no running process clears the target
  and calls `_launch` (`:647`).
- So "inject_inbound always starts an agent" is false. It is indirect and
  conditional:
  - `restart_backoff_s` defaults to 5.0 s (`listener/config.py:26`, applied at
    `listener/topsailai_cli_agent.py:724`), so a launch inside the backoff
    window is skipped;
  - an uncertain observation returns `None` and launches nothing;
  - the queue is bounded at `DEFAULT_QUEUE_MAX = 100` (`listener/config.py:41`),
    and a full queue drops the message (`:739`);
  - a non-allowlisted `user_id` is dropped (`:681`);
  - a `/` command and a blocked short text such as `cd`, `ls`, `list`, `lb`
    are answered or refused locally and never reach the agent (`:709`, `:723`).
- A failed delivery is retried every `QUEUE_RETRY_S = 2.0` s
  (`listener/weixin_listener.py:67`) and put back at the FRONT of the queue
  (`:480-484`), so ordering is kept.
- The injected message carries an empty context token, and `remember_context`
  returns immediately on an empty token (`listener/state.py:89-90`). An injected
  message therefore cannot create a new conversation: the answer reaches WeChat
  only while a token from a recent real message is still cached.

## Comparison

| | `send` | `inject_btw` | `inject_inbound` |
|---|---|---|---|
| Direction | out to WeChat | into a live agent | into the listener intake |
| Recipient | `to` user id | latest recorded session | `user_id` |
| Starts an agent | no | never | later, in the delivery worker, only when the listing confirms none is running |
| Needs a cached context token | yes, or it refuses | no | no, and it cannot create one |
| Passes the inbound gates | no | no | yes: allowlist, dispatch, short-message guard, queue bound |
| Failure shape | `ok:false` + `error` | `ok:true, injected:false` + `reason` | `ok:false` + `error`, or a silent drop inside the intake |

## The eleven bridge actions

Dispatch: `listener/bridge_server.py:246-269`.

To the operator's WeChat (7):

| Action | Handler | Notes |
|---|---|---|
| `send` | `:271` | text to an explicit `to` |
| `send_media` | `:399` | image, video, voice, or file to an explicit `to` |
| `send_media_now` | `:431` | media to the waiting conversation; carries no recipient |
| `reply_pending` | `:491` | text to the waiting conversation, consuming the marker; called only by tests today |
| `reply_agent` | `:541` | final answer without consuming the marker; `hooks/weixin_reply.py:284` |
| `notify_pending` | `:631` | input notice without consuming the marker; `hooks/weixin_notice.py:322` |
| `reply_now` | `:648` | mid-turn reply keeping the marker; `plugin_weixin/weixin_chat.py:72`, `scripts/weixin_send.py:298` |

To the agent (2):

| Action | Handler | Notes |
|---|---|---|
| `inject_inbound` | `:753` | synthetic inbound message through the listener intake |
| `inject_btw` | `:808` | side injection into a live agent, never launching |

Query (2):

| Action | Handler | Notes |
|---|---|---|
| `recent` | `:883` | newest inbound messages, or both directions when `include_outbound` is true (each message then carries a `direction`); `plugin_weixin/weixin_tool.py:146`, `scripts/weixin_send.py:235` |
| `status` | `:900` | login state, account id, last error, pending-reply marker; `plugin_weixin/weixin_tool.py:172`, `scripts/weixin_send.py:197` |

## Where the code lives

| Path | Role |
|---|---|
| `listener/bridge_server.py` | the socket server and the eleven actions |
| `listener/weixin_listener.py` | the resident listener: intake, queue, delivery worker |
| `listener/topsailai_cli_agent.py` | target resolution, launch decision, `runtime btw` and pipe delivery |
| `listener/state.py` | context tokens, recent messages, pending-reply marker |
| `plugin_weixin/weixin_bridge.py` | shared socket client used by every tool and script |
| `scripts/weixin_send.py` | operator CLI for `send`, `reply_now`, `recent`, `status` |
| `scripts/weixin_inject.py` | operator CLI for `inject_inbound` |

Line numbers above were read from the source when this document was written.
The function name is the stable anchor; re-read the file before relying on a
number.

## Pitfalls

- A `send` to a user who has never messaged the bot fails with
  `no conversation with ...`. That is WeChat's rule, not a bridge bug.
- `inject_btw` answering `ok:true` does not mean the message was delivered: read
  `injected`. `injected:false` is the normal answer when no agent is running.
- `inject_inbound` answering `ok:true` means the message entered the intake, not
  that an agent received it. The allowlist, the command dispatcher, the
  short-message guard and the queue bound all run after that reply.
- An injected message cannot start a conversation. Without a cached context
  token the agent's answer has nowhere to go.
- `inject_btw` never launches an agent by design. If a producer needs the agent
  to exist, it must use `inject_inbound` or start the agent itself.
