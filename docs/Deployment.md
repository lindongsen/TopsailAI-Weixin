---
maintainer: AI
author: DawsonLin
workspace: .
ProjectFolder: .
ProjectRootFolder: .
ProjectCode: TOPSAILAI
programming_language: python
---

# Deployment and Operation

This document explains how to put the WeChat bridge on a host and how to use it
afterwards. It is the operational companion to `README.md`: the README explains
why the bridge is built this way, this document explains what to type.

Paths below are relative to the project folder unless they start with `/`.
`<project>` stands for the absolute path of the project folder on the target
host, for example `/opt/topsailai-weixin` for a package install.

## What is deployed

One host, one systemd unit, no inbound port, no database, no container.

| Piece | Runs as | Started by |
|---|---|---|
| `listener/weixin_listener.py` | resident systemd service | `topsailai-weixin.service` |
| `hooks/weixin_reply.py` | short-lived hook per final answer | TopsailAI, from the listener's environment |
| `hooks/weixin_notice.py` | short-lived hook per input prompt | TopsailAI, from the listener's environment |
| `hooks/weixin_tool_notify.py` | Hook Point Module inside the agent process | TopsailAI, bound through `TOPSAILAI_HOOK_POINTS` |
| `hooks/weixin_summary_notify.py` | Hook Point Module inside the agent process | TopsailAI, bound through `TOPSAILAI_HOOK_POINTS` |
| `web/web_server.py` | resident systemd service | `topsailai-weixin-web.service` |
| TopsailAI agent | one headless agent session | the listener, through the public `topsailai` CLI |

The listener is the long-lived process that owns the bot. It owns the bot token
and the long-poll cursor, and it owns the lifecycle of the agent it launched.
The web channel is a second long-lived process, but it owns no credential and no
conversation state: it is a client of the bridge socket. The agent is not a
child of the listener: it is launched through the CLI, which reparents it, so
the listener stops it explicitly with `topsailai workspace kill` during
shutdown. It asks for a graceful exit first and signals the exact process only
when the agent is busy or does not leave in time.

The bridge only talks outward: HTTPS long polling to the iLink API. Nothing
needs to be reachable from the internet, so no firewall rule or reverse proxy is
required.

## Prerequisites

Check each item before installing. `scripts/install-service.sh` refuses to run
when one is missing, and prints which one.

| Requirement | Why | Check |
|---|---|---|
| Linux with systemd | the listener is a service, not a foreground process | `systemctl --version` |
| root access | the unit is written to `/etc/systemd/system` | `id -u` returns `0` |
| `uv` on `PATH` | dependencies and the interpreter are managed by uv | `command -v uv` |
| `topsailai` CLI on `PATH` | every launch, probe and delivery goes through it | `command -v topsailai` |
| Python 3.11 or newer | `pyproject.toml` requires it; uv provides it | `uv run python -V` |
| A WeChat account that will own the bot | the bot identity is bound by QR scan | a phone with WeChat |
| Outbound HTTPS to the iLink API | long polling | `curl -sI https://ilinkai.weixin.qq.com`; any HTTP status proves reachability, and `405` is the normal answer to a `HEAD` request |

There is no virtualenv to create by hand. `uv sync` is run by the install and
login scripts, and `uv.lock` pins `weixin-bot-sdk==0.2.0` because that package is
a community port rather than a Tencent release.

## Install from a `.deb` package

The four steps below describe a source install. A Debian package is also
supported, and it is the faster path when the target host has no checkout.

```bash
make deb            # build dist/topsailai-weixin_<version>_all.deb
make verify-package # list the contents and prove no secret ships
make deploy DEPLOY_HOST=<ssh-host>  # copy to that host and run dpkg -i
```

`make deploy` takes the target host as a parameter and refuses to run without
it, because a project must not hardcode one operator's machine.

The package installs to `/opt/topsailai-weixin` and carries the listener, the
hooks, the scripts, `uv.lock`, `pyproject.toml`, the unit template, the
`config/weixin.env` template, `skills/topsailai-weixin/SKILL.md`, `README.md`
and `docs/`. It deliberately does not carry `.state/`, so no credential and no
runtime file is ever published.

Two consequences follow from that omission:

- **Credentials are placed out of band.** Copy `.state/credentials.json` to
  `<state>/credentials.json` with mode `0600` after installing, or run
  `./scripts/login.sh` on the target host to scan a QR code.
- **The service is not started by the package.** `postinst` creates `<state>`
  with mode `0700` and the `workspace/` folder, and stops there. Run
  `sudo /opt/topsailai-weixin/scripts/install-service.sh` when you are ready,
  because starting a second poller against a bot identity that another host is
  already polling makes both hosts drop messages.

`config/weixin.env` is declared in `conffiles`, so an operator edit survives an
upgrade. `postrm` preserves `<state>/` even on purge, so removing the package
never destroys the bot identity.

### The web channel is its own package

The web channel ships as a second package, `topsailai-weixin-web`, because it is
a separate process with its own unit, its own configuration template and its own
lifecycle. It installs to `/opt/topsailai-weixin-web` and carries `web/`, the
shared bridge client `plugin_weixin/weixin_bridge.py` it imports, its unit
template and its `config/weixin-web.env` template. The listener package no
longer carries `web/`, so the channel has exactly one owner.

```bash
make deb-web            # build dist/topsailai-weixin-web_<version>_all.deb
make verify-web-package # list the contents and prove no secret ships
make deploy-web DEPLOY_HOST=<ssh-host>  # copy to that host and run dpkg -i
```

The package depends on `topsailai-weixin`, so install the listener package
first; `dpkg` refuses the web package otherwise. Unlike the listener, the web
channel needs no QR login and no credential, so its `postinst` renders the unit,
enables it and starts it: the channel is managed by systemd from the moment the
package is installed. `prerm` stops, disables and deletes the unit on remove and
purge, and leaves it running during an upgrade for `postinst` to restart.

The unit runs `/usr/bin/python3` directly rather than `uv`: the channel is
stdlib-only Python, so it needs no virtualenv and no network at service start.
It runs as the listener unit's `User=` when that unit is installed, because the
bridge socket is mode `0600` and owned by the listener's account.

`config/weixin-web.env` is declared in `conffiles`, so an operator edit survives
an upgrade. The unit sources the gateway `weixin.env` first and
`config/weixin-web.env` second, so a value set in the gateway file wins over the
web file's default. Both files use `${VAR:-default}`, which systemd's
`EnvironmentFile` does not expand, so the unit sources them with bash, the same
way the listener unit does.

The skill document ships inside the package at
`/opt/topsailai-weixin/skills/topsailai-weixin/SKILL.md`, and `postinst` links
it into this project's own workspace at
`/opt/topsailai-weixin/workspace/.topsailai/skills/topsailai-weixin`. The link
is local to the install tree on purpose: the agent that reads the skill is the
one this bridge launches, whose workspace is `<install>/workspace`, so no
global skill home is touched and two hosts never share one skill directory.
`postrm` removes only that link, leaving a real directory at the same path
alone.

### The CLI directory must contain the driver executables

`scripts/install-service.sh` derives the unit's `PATH` entry from
`dirname "$(command -v topsailai)"`. The CLI resolves its driver executables
(`topsailai_agent_chats`, `topsailai_launch_agent`, `topsailai_count_tokens`)
from `PATH`, so that directory must be the real bin directory that holds them.

A symlink such as `/usr/local/bin/topsailai` breaks this: the derived directory
becomes `/usr/local/bin`, which has no drivers, and every launch fails with the
opaque `spawn_failed` code. Put the real bin directory on `PATH` instead, for
example through `/etc/profile.d/topsailai-path.sh`.

## Deploy in four steps

Run the steps in order. Each one is idempotent enough to re-run after a failure.

### Step 1: place the code

Clone or copy the project to its final location and enter it:

```bash
cd <project>
```

The location matters for two reasons. The unit's `WorkingDirectory` is the
project folder, so relative paths such as `listener/weixin_listener.py` and
`config/weixin.env` resolve there. And the agent workspace defaults to the
`workspace/` folder beside the scripts, so the agent never sees this project's
source tree.

### Step 2: configure the operator settings

Edit `config/weixin.env`. Every value uses the `${VAR:-default}` form, so a value
already exported in the environment wins over the file, and an empty file still
starts. The installer seeds the gateway copy
(`{TOPSAILAI_HOME}/gateway/topsailai-weixin/weixin.env`) from this template when
it is absent, so an edit made before the first install reaches the service. After
that the gateway copy is the live file: edit it there, not in the template.

The two values worth reviewing before the first start:

| Variable | Default | What to do |
|---|---|---|
| `TOPSAILAI_WEIXIN_ALLOWED_USERS` | empty | set it to your own WeChat user id; an empty value accepts everyone |
| `TOPSAILAI_WEIXIN_WORKSPACE` | `<gateway>/workspace` | change only if the agent should work in another folder |

An empty allowlist accepts every user who messages the bot, so anyone who finds
the bot can drive the agent. The value is the inbound `from_user_id`, which is
the sender, not the bot's own id. The listener log records it on every delivery:

```text
delivered 10 bytes from <sender-id> to <session>/<pid>
```

Add more ids separated by commas to let other people in.

The full variable list, with types and defaults, is in
`docs/Environment_Variables.md`. Do not duplicate those values here.

### Step 3: log in once by QR scan

```bash
./scripts/login.sh
```

The script draws a scannable QR code in the terminal and prints the login URL
underneath as a fallback for terminals that cannot render block characters. Scan
it with the WeChat account that should own the bot.

The credentials are written to `<state>/credentials.json` with mode `0600`, and
the state directory is created with mode `0700`. `login.sh` sources
`config/weixin.env`, so `<state>` is the value of `TOPSAILAI_WEIXIN_STATE_DIR`,
which that file defaults to `<project>/.state`. Only a bare listener run with no
environment at all falls back to `~/.topsailai-weixin`, and the installed service
always sets the variable explicitly.

To ignore a stored token and request a fresh QR code, pass the listener's own
flag through the script:

```bash
./scripts/login.sh --force-login
```

`--force` is accepted too, because argparse resolves it as an unambiguous
abbreviation of `--force-login`.

The token cannot be refreshed programmatically. A session expiry (`ret: -14` in
the log) is resolved by logging in again, not by restarting the service.

### Step 4: install and start the service

```bash
sudo ./scripts/install-service.sh
```

The script performs these actions and stops at the first failure:

1. verifies systemd, `uv`, the `topsailai` CLI, the unit template, and root;
2. resolves the real `uv` path and the directory holding `topsailai`, because a
   systemd service gets a minimal `PATH` that does not include the CLI;
3. creates the gateway directory, seeds its `weixin.env` from
   `config/weixin.env` when absent, and links `<gateway>/workspace` to the
   workspace folder;
4. runs `scripts/service-preflight.sh` with the gateway `weixin.env` as its
   fourth argument, so the workspace and state paths that file defines are the
   ones validated;
5. refuses to continue when `<state>/credentials.json` is missing, which means
   the login step was skipped;
6. runs `uv sync`;
7. substitutes the project path, the gateway path, the operator account, the
   home directory, the `uv` path and the CLI directory into
   `deploy/topsailai-weixin.service`, and writes the result to
   `/etc/systemd/system/topsailai-weixin.service`;
8. runs `daemon-reload`; it enables the unit at boot only when no failover unit
   is installed, and disables it otherwise;
9. restarts the unit only when it was already running on this host, and leaves
   it stopped otherwise;
10. waits up to 20 seconds for `<state>/bridge.sock` to appear, and reports the
    journal command when it does.

The service account is the account that ran `sudo`, not necessarily root. The
unit is restarted automatically if it crashes. Boot-time ownership belongs to
the failover component when one is installed: enabling the bridge on both hosts
would make them poll the same bot after a reboot, so the installer disables the
bridge in that case. For the same reason the installer never starts a bridge
that was stopped: installing a package must not change which host owns the bot.

## Verify the deployment

```bash
./scripts/attach.sh
```

The script reports the service state, the state directory, the recorded session,
the agent PID, whether the CLI still considers that agent reachable, and the last
20 listener log lines. A fresh install shows:

```text
service:   active
session:   none recorded (the listener records one on the first message)
```

`none recorded` is correct before the first message: the listener launches the
agent on demand, so no agent exists until someone writes to the bot.

Then send the bot a message from an allowlisted WeChat account. The conversation
should receive `ℹ️ Message received.` followed by the agent's answer.
The listener log records the launch and the delivery:

```text
agent launch submitted for generated session wa-...
delivered through CLI to wa-.../<pid>: 26 bytes
```

Follow the service log with:

```bash
journalctl -u topsailai-weixin -f
```

## What the unit sets, and what lives in weixin.env

The unit is not just a command wrapper, but it is deliberately small. It keeps
only the host plumbing that must not be overridden by a file:

| Setting | Why it stays in the unit |
|---|---|
| `HOME` | the account's home directory, resolved at install time |
| `PATH` | must include the TopsailAI CLI directory; a sourced file cannot be trusted to name it |
| `DBUS_SESSION_BUS_ADDRESS` | host-level dbus guard for `glab` |
| `TOPSAILAI_CMD_ENV_KEYS` | the exec_cmd whitelist escape hatch that forwards the dbus address |

Everything else is in the gateway `weixin.env`, seeded from `config/weixin.env`
and sourced by `ExecStart`. That includes the workspace and state paths and the
agent-side TopsailAI settings, each with a failure mode when removed:

| Setting | Effect when missing |
|---|---|
| `TOPSAILAI_WEIXIN_WORKSPACE` | the agent runs in the wrong folder, or preflight fails |
| `TOPSAILAI_WEIXIN_STATE_DIR` | credentials, bridge socket and log land in the fallback directory |
| `TOPSAILAI_INPUT_PIPE_ENABLED=1` | `topsailai runtime send` has no pipe to write through, so no message is delivered |
| `TOPSAILAI_CHAT_MULTI_LINE=1` | the agent reads one line and silently truncates a multi-line WeChat message |
| `TOPSAILAI_HOOK_SCRIPTS_POST_FINAL_ANSWER` | the answer never leaves the agent's terminal, so WeChat gets nothing |
| `TOPSAILAI_HOOK_SCRIPTS_BEFORE_INPUT_MESSAGE` | the operator cannot see which input the agent waits for |
| `TOPSAILAI_HOOK_SCRIPTS_BEFORE_INPUT_YES` | a yes/no confirmation is invisible, so the agent looks hung |
| `TOPSAILAI_HOOK_SCRIPTS_BEFORE_INPUT_DECISION` | a decision prompt is invisible, so an operator away from the terminal cannot answer |
| `TOPSAILAI_PLUGIN_TOOLS` | the mid-turn reply tool is not published |

Two rules about these values are easy to break and hard to diagnose.

**Hook values must stay quoted.** Each hook value contains spaces:

```bash
TOPSAILAI_HOOK_SCRIPTS_POST_FINAL_ANSWER="${TOPSAILAI_HOOK_SCRIPTS_POST_FINAL_ANSWER:-<project>/hooks/weixin_reply.py timeout=20 env_keys=TOPSAILAI_WEIXIN_STATE_DIR,TOPSAILAI_WEIXIN_BRIDGE_SOCKET,TOPSAILAI_WEIXIN_TIMEOUT_MS}"
```

An unquoted value is split by the shell into three separate assignments, so the
hook loses `env_keys`, cannot reach the bridge socket, and the reply never
arrives, with nothing in the log explaining why.
`tests/unit/test_config_and_log.py` asserts that every hook line stays quoted and
keeps its complete `env_keys`.

**`config/weixin.env` must stay sourced by bash.** The unit runs:

```ini
ExecStart=/bin/bash -c 'PROJECT_DIR=<project> GATEWAY_DIR=<gateway>; set -a; . <gateway>/weixin.env; set +a; exec <uv> run --quiet python listener/weixin_listener.py'
```

systemd's `EnvironmentFile` does not expand `${VAR:-default}`: it would pass the
literal text `${TOPSAILAI_WEIXIN_BASE_URL:-}` as the value, producing a garbage
base URL and crashing the listener on startup. Keep the `${VAR:-default}` form
and keep the bash wrapper; changing either one breaks the other.

`PROJECT_DIR` and `GATEWAY_DIR` are shell variables, not exported ones: the
sourced file uses them to derive its defaults, and `set -a` only exports
assignments made after it, so neither leaks into the listener's environment.
Because the file is sourced from the gateway directory, its own location cannot
tell it where the project tree is, which is why the unit passes `PROJECT_DIR`.

`service-preflight.sh` runs before `ExecStart` and receives the same env file as
its fourth argument, so it validates the workspace the listener will actually
use rather than the template default.

### The vision tool is enabled in the workspace, not in the unit

An inbound WeChat image reaches the agent as an absolute local path, so the agent
needs a multimodal tool to open it. That tool ships disabled, and the unit
deliberately does **not** set `TOPSAILAI_ENABLED_TOOLS`, because the variable is an
allowlist rather than an on-switch: a value without a `+` entry silently disables
every built-in tool it does not name.

Measured against the installed TopsailAI source with this project's plugin tools
published through `TOPSAILAI_PLUGIN_TOOLS`, naming one tool leaves the agent
almost helpless:

| Value | Registered tools | `cmd_tool` | `file_tool` | plugin tool | multimodal |
|---|---|---|---|---|---|
| unset | 25 | yes | yes | yes | no |
| `multimodal_readonly_tool` | 3 | **no** | **no** | **no** | yes |
| `+` | 25 | yes | yes | yes | no |
| `+;multimodal_readonly_tool` | 28 | yes | yes | yes | yes |

Enable it in the agent workspace `.topsailai/settings.yaml`, which the launcher
merges over the inherited environment:

```yaml
environment:
  _:
    TOPSAILAI_ENABLED_TOOLS: "+;multimodal_readonly_tool"
```

The `+` entry keeps the defaults and the named tool is added on top, so the agent
keeps `cmd_tool` and `file_tool` while gaining `recognize_image`,
`recognize_voice`, and `recognize_video`. `+` alone adds nothing, so it does not
enable the vision tool.

This is a workspace setting, not a service setting, so it survives a service
restart without touching the unit and it applies to every agent launched in that
workspace. Without it the image still arrives as a path, but the agent has no tool
to open it and answers from the path string alone.

## Daily use

### Talking to the agent

Message the bot from an allowlisted account. The listener queues the message,
launches an agent if none is available, waits for the agent to become ready, and
delivers the text. The answer is sent back into the same conversation, verbatim
and without a prefix.

Two hard limits come from WeChat, not from this project:

- **No proactive messages.** A reply needs a per-conversation `context_token`
  that only an inbound message provides, so someone who never messaged the bot
  cannot be contacted.
- **Text is chunked at 2000 characters.** Long answers are split automatically.

### Sending images, video, voice, and files

The `weixin_media_tool-send_media` action sends one local file to the WeChat
conversation the agent is answering. It takes an absolute source path and one
kind: `image`, `video`, `voice`, or `file`. It carries no recipient parameter:
the bridge addresses the conversation currently recorded as waiting, or the
configured operator when the turn was started from a channel that never reached
WeChat, and it never consumes the pending marker. The recipient-bearing
`weixin_tool-send_media` action stays disabled with the rest of `weixin_tool.py`.
WeChat currently accepts outbound bot voice items but does not render them in
clients.

The listener does not accept arbitrary host paths. The resolved source must stay
below one of the comma-separated roots in
`TOPSAILAI_WEIXIN_OUTBOUND_MEDIA_DIRS`. The default permits the agent workspace
and the bridge's inbound-media directory. Add another absolute root only when
the agent must deliberately send files from it; never approve `/`, a home
directory, or a shared secret/configuration directory. A symlink that resolves
outside an approved root is rejected.

Images, files, and voice sources are limited to 20 MiB. Video sources are
limited to 64 MiB. Image, video, and voice kinds also require an extension that
matches the kind. The tool always sends `fallback_as_file=true` and exposes no
parameter for it. Voice is known not to render as a native bot item, so the
listener converts it to MP3 and sends the MP3 as a file. Image and video first
use their native item and retry the unchanged source as a file only when upload
or final send reports a failure. File already uses the fallback form. The bridge
still accepts `fallback_as_file=false` from other callers, which disables these
retries and makes voice return unsupported.

Voice-to-MP3 fallback requires `ffmpeg` on the listener host. The Debian package
declares `ffmpeg` as a runtime dependency; source-based installations must
provide it separately before voice fallback is used.

Outbound media uses the same conversation context-token rule as text: a user
who has never messaged the bot cannot receive a proactive media message. A tool
result of `ok` means the encrypted CDN upload completed and the final iLink send
was accepted. Upload or final-send failures are returned as errors. The bridge
cannot observe whether the client displayed an API-accepted native item, so
client-side non-rendering does not trigger a duplicate file send.

Changing `TOPSAILAI_WEIXIN_OUTBOUND_MEDIA_DIRS` or deploying this feature does
not affect the running listener until it is restarted. Review the configuration
and run the normal service restart only after the current host has authority to
poll this bot; never start a second listener on a standby host.

### Status lines

The service terminal is not visible, so every stage is echoed into the
conversation that sent the message. Each line starts with `ℹ️ `, which
keeps it distinguishable from the agent's own answer.

| Stage | Text |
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

Set `TOPSAILAI_WEIXIN_PROGRESS=0` in `config/weixin.env` and restart the service
to keep the conversation quiet.

The two per-message receipts (`Message received.` and `Message delivered to the
agent.`) are sent at most once per conversation inside
`TOPSAILAI_WEIXIN_RECEIPT_WINDOW_S` seconds (default 300), so a burst of messages
from the operator does not flood the chat. Every other status line is still sent.
Set the window to `0` to disable the throttle and send every receipt as before.

### Status Symbols

The leading symbol of a status line must convey the actual status, so the
operator can read the outcome at a glance on a phone screen.

- Rejected, failed, or error messages use `❌` (big red), not `ℹ️`.
- Symbol mapping: `❌` for rejection, failure, or error; `✅` for success or
  completion; `🔄` for in-progress or running; `ℹ️` for informational only.
- This applies to every WeChat message, including task results, error reports,
  and status updates.

Human's rule, 2026-12-17: "这种消息前面那个符号应该用大红色的❌".

### Input notices

When the agent waits for the next message, for a yes/no confirmation, or for a
human decision, the conversation receives a notice beginning with
`❓ [<identity>] [Input needed] `. The tag is deliberately not the status tag: a
status line reports a stage and needs no reply, while this notice asks the
operator to decide and type an answer, so it must not read like a report. The
identity tag names the waiting agent as `manager`, `member:<name>`, or `unknown`,
because one conversation carries the Manager and every member, so the operator
must know whose intermediate result he is reading. The hook resolves the label
from the session metadata TopsailAI publishes plus the ancestor chain of its own
process, and reports `unknown` rather than guessing, because a wrong label would
make a member's intermediate result read as the Manager's answer. The decision
checkpoint carries the actual question, so the operator can answer from the
phone; the other two fall back to
`❓ [<identity>] [Input needed] The agent is waiting for your answer.` because
their default prompt is applied after the hook has already run. The notice peeks
at the pending conversation instead of consuming it, so the final answer still
reaches the right person. A turn started from a terminal messages nobody.

### Reply routing

The reply hook runs after every final answer, including turns started from a
terminal. The listener records which conversation is waiting and the bridge
consumes that marker atomically, so a terminal turn sends nothing to WeChat.

### The local web channel

The web channel is a local page that mirrors the WeChat conversation. It is a
separate process beside the listener and a client of the bridge socket, so it
never owns the bot token, never polls WeChat, and never reads the listener's
state files. It ships as its own package and runs as its own systemd unit, so it
is enabled and started by the package install rather than by hand:

```bash
sudo systemctl status topsailai-weixin-web
journalctl -u topsailai-weixin-web -f
```

It binds `127.0.0.1:8787` by default and serves the page at `/`. The page shows
the conversation the way WeChat shows it: the messages the bridge has received
from WeChat and the messages the bridge sent to it, in one list ordered by
arrival and each labelled with its direction, so a reply the agent sends to the
external WeChat user appears on the page too. The page also lets the operator
type one message; that message enters the listener's own inbound intake and is
mirrored to the configured WeChat conversation. There is no login and no user
identity: the single recipient is the configured operator, resolved from the
first entry of `TOPSAILAI_WEIXIN_ALLOWED_USERS`, so an empty allowlist leaves no
recipient and the channel refuses to send.

Access control is structural rather than a login: the server binds loopback by
default, refuses a request whose Host header is not an allowed host name,
requires a JSON content type and a custom request header on the send endpoint so
a cross-origin page cannot drive it, and bounds the request body. The outbound
half is read through the same `recent` action with its opt-in
`include_outbound` parameter, and an outbound message is recorded only after the
send to WeChat succeeded, so a refused or failed send never appears on the page.

The channel adds no bridge action and reuses the existing `recent`, `status`,
`send` and `inject_inbound` actions. Its settings are
`TOPSAILAI_WEIXIN_WEB_HOST`, `TOPSAILAI_WEIXIN_WEB_PORT`,
`TOPSAILAI_WEIXIN_WEB_MAX_MESSAGES` and `TOPSAILAI_WEIXIN_WEB_ALLOWED_HOSTS`,
read from `config/weixin-web.env`; see `docs/Environment_Variables.md`.

The listen address and the port are both configuration, never a constant in the
unit: edit `TOPSAILAI_WEIXIN_WEB_HOST` or `TOPSAILAI_WEIXIN_WEB_PORT` in
`/opt/topsailai-weixin-web/config/weixin-web.env` and restart the unit. The
default port is `8787`; change it when another process already holds that port,
and add the host name to `TOPSAILAI_WEIXIN_WEB_ALLOWED_HOSTS` when binding a
non-loopback address, or every request is refused by the Host check.

## Routine operations

| Task | Command |
|---|---|
| show state and recent log | `./scripts/attach.sh` |
| start the service if stopped | `./scripts/start.sh` |
| stop the service | `sudo systemctl stop topsailai-weixin` |
| restart after a config change | `sudo systemctl restart topsailai-weixin` |
| follow the log | `journalctl -u topsailai-weixin -f` |
| stop the web channel | `sudo systemctl stop topsailai-weixin-web` |
| restart the web channel after a config change | `sudo systemctl restart topsailai-weixin-web` |
| follow the web channel log | `journalctl -u topsailai-weixin-web -f` |
| run the test suite | `./scripts/test.sh` |

`start.sh` delegates to systemd and then shows the state. It never starts a
foreground listener, because a second listener would compete for the same
getupdates cursor. The listener also holds an instance lock at
`<state>/listener.lock`, so a stray second copy exits with
`another weixin listener already holds`.

### Changing configuration

| What changed | What to do |
|---|---|
| a value in `config/weixin.env` | edit the gateway `weixin.env`, then `sudo systemctl restart topsailai-weixin` |
| the allowlist | same as above; the list is read once at startup |
| the agent workspace or state directory | edit the gateway `weixin.env`, then restart |
| a hook timeout | edit the gateway `weixin.env`, then restart |
| `HOME`, `PATH`, the dbus guard | edit `deploy/topsailai-weixin.service`, then re-run `sudo ./scripts/install-service.sh` |
| the web listen address or port | edit `TOPSAILAI_WEIXIN_WEB_HOST` or `TOPSAILAI_WEIXIN_WEB_PORT` in `/opt/topsailai-weixin-web/config/weixin-web.env`, then `sudo systemctl restart topsailai-weixin-web` |
| the web allowed host names | edit `TOPSAILAI_WEIXIN_WEB_ALLOWED_HOSTS` in the same file, then restart the web unit |

The file is sourced at process start, so nothing takes effect until the service
restarts. The gateway `weixin.env` is seeded from `config/weixin.env` only when
it is absent, so a template change does not reach an existing host file.

### Upgrading

```bash
cd <project>
git pull
sudo ./scripts/install-service.sh
```

The install script re-runs `uv sync`, rewrites the unit from the template, and
restarts the service. Re-running it is the supported upgrade path, because it
also refreshes the substituted paths when `uv` or the CLI moved.

The login survives an upgrade: `credentials.json` lives in the state directory,
which the install script does not touch.

### Uninstalling

```bash
sudo systemctl disable --now topsailai-weixin
sudo rm /etc/systemd/system/topsailai-weixin.service
sudo systemctl daemon-reload
```

This stops the listener and removes the unit. The state directory is left in
place on purpose: it holds the bot credentials, and `.state/credentials.json` is
tracked by git in this project, so deleting it means scanning a new QR code.
Remove `<project>/.state` only when the bot identity should be discarded.

The web channel package is upgraded and removed the same way, with its own
package name:

```bash
sudo dpkg -i topsailai-weixin-web_<version>_all.deb   # upgrade: postinst restarts the unit
sudo dpkg -r topsailai-weixin-web                     # prerm stops, disables and deletes the unit
```

Removing the web package leaves the listener package, its credentials and its
state directory untouched, because the channel owns none of them.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `not logged in yet` | run `./scripts/login.sh` before installing |
| `uv is not installed` | install uv, or fix `PATH` for the account running the script |
| `the topsailai CLI is not on PATH` | install the CLI or export its directory before running the install script |
| `run as root` | re-run the install script with `sudo` |
| `bridge is not running` | the service is stopped: `sudo systemctl start topsailai-weixin` |
| `ret: -14` in the log | the session expired: `./scripts/login.sh --force-login` |
| reply never arrives | the hook script is not executable, the input pipe is disabled, or a hook value lost its quotes in the unit |
| `Permission denied` exit 126 | `chmod 0755 hooks/weixin_reply.py hooks/weixin_notice.py` |
| `another weixin listener already holds` | a second listener was started; stop it and use the service |
| agent never becomes ready | `topsailai workspace list -s <session> --json --include-runtime`; a missing row means the launch failed |
| `ℹ️ Agent is not ready; the message remains queued.` | no listing row appeared within `TOPSAILAI_WEIXIN_PIPE_WAIT_S` |
| `generation_mismatch` in the log | the recorded target was replaced; the stale record is dropped and a new agent is launched |
| `systemctl show topsailai-weixin -p Environment` shows `timeout=` or `env_keys=` as separate variables | a hook value lost its quotes in the gateway `weixin.env` |
| `[Errno 2] No such file or directory: 'topsailai'` | the unit's `PATH` does not include the CLI directory; re-run the install script so it is resolved again |

Readiness is judged from the workspace listing row, never from the runtime probe.
A healthy agent of this driver reports `state: unavailable` with
`endpoint_missing` because no control socket is created, yet `runtime send`
still succeeds. Do not treat that probe result as a failure.

## Security notes

- **The allowlist is the access control.** An empty
  `TOPSAILAI_WEIXIN_ALLOWED_USERS` lets any stranger who finds the bot drive the
  agent. Keep at least one id in it.
- **The bot is a conversation channel, not an assistant.** The service does export
  `TOPSAILAI_PLUGIN_TOOLS=<project>/plugin_weixin` through `weixin.env`, so the folder is scanned,
  but `weixin_tool.py` keeps `FLAG_TOOL_ENABLED = False`. The agent therefore gets
  no `weixin_tool-send`, `weixin_tool-recent` or `weixin_tool-status` tool and
  cannot read or answer other people's conversations. Only `weixin_chat.py` and
  `weixin_media_tool.py` enable themselves, and both address only the waiting
  conversation or the configured operator, never an arbitrary recipient. The
  withheld capability comes from that flag, not from the folder being unpublished.
- **Credentials are local files.** `credentials.json` is mode `0600` inside a
  `0700` directory, and the bridge socket is mode `0600`. Both live under the
  state directory, which is the only place the listener writes.
- **The credentials file is tracked by git in this project.** Treat the
  repository as secret-bearing, and do not copy `.state/credentials.json` into a
  shared or public repository.
- **The service is confined.** `NoNewPrivileges=yes` is set, and the listener
  needs no filesystem access outside its state directory and the agent
  workspace. `PrivateTmp=no` is deliberate: a private `/tmp` is recreated on
  every restart, and the previous one is orphaned as a dangling bind mount whose
  backing directory is gone. `/tmp` then still resolves and `stat` succeeds, but
  every create returns `ENOENT`, so agent tasks cannot stage temporary files.
  Sharing the host `/tmp` keeps temporary files working across restarts.
- **The agent cannot edit the bridge.** It runs in `workspace/`, not in the
  project folder, so it never sees `listener/`, `hooks/`, or `config/`.

## Bounded retention

Nothing grows without limit, which matters because the listener runs for weeks.

| Resource | Bound |
|---|---|
| listener log | rotated at 5 MB, 3 backups kept, every deletion logged |
| recent messages | 200 inbound and 200 outbound, each buffer dropping its oldest |
| context tokens | 200, least recently used evicted |
| inbound queue | 100 pending messages, then new ones are dropped |
| progress queue | 50 pending reports, oldest dropped |

The log size and backup count are configurable through
`TOPSAILAI_WEIXIN_LOG_MAX_BYTES` and `TOPSAILAI_WEIXIN_LOG_BACKUPS`.

## Relocating the state directory

`TOPSAILAI_WEIXIN_STATE_DIR` may point anywhere, but the bridge socket lives
inside it and a Unix socket path is limited to 108 bytes. A long state path makes
the socket bind fail at startup. Keep the state directory short, and prefer the
default `<project>/.state`.

## Running as an agent-only service with the connect marker

One marker file decides whether the listener connects to external WeChat at
startup. This lets the same systemd unit run as an agent-only service on a host
that must not touch WeChat, without a second unit and without externalizing any
in-memory state.

The gate is complementary to the failover component: failover decides which host
runs the bridge unit, and the marker decides whether that unit talks to WeChat.
A marker-closed listener never attempts a WeChat login, because a second QR
login would evict the session held by the primary host.

How it works:

- The marker path is `TOPSAILAI_WEIXIN_CONNECT_MARKER_PATH`, default
  `<state>/connect.enabled`.
- File present: the listener skips WeChat login and polling, but keeps the
  bridge socket, the cluster watcher, the delivery worker, and the agent
  delivery path running. Outbound sends are refused with an explicit marker
  reason.
- File absent: the listener connects to WeChat as before.
- Unreadable marker: logged and treated as absent, so the gate fails open.
- The whole gate can be disabled with `TOPSAILAI_WEIXIN_CONNECT_MARKER=0`.
- The marker is read once at startup; changing it requires a restart.

To close the gate on a host:

```bash
touch <state>/connect.enabled
systemctl restart topsailai-weixin.service
```

To reopen it:

```bash
rm <state>/connect.enabled
systemctl restart topsailai-weixin.service
```

The operator or the failover component owns the marker file; the listener only
reads it and never writes or deletes it.

## Populating the secondary workspace

The agent reads its standing instructions from the workspace, not from the
project source tree. A secondary that starts with an empty workspace answers
from general knowledge only, because it has no project context.

The launcher injects `AGENTS.md`, `LEARN.md`, and `MEMORY.md` from the workspace
root automatically, so a copied `MEMORY.md` becomes standing instructions for
every agent run on that host. Copy it deliberately, and review it first.

Copy these:

| Item | Why |
|---|---|
| `workspace/MEMORY.md` | standing instructions the agent reads on every run |
| `workspace/issues/` | the recorded defects and their resolutions |

Do not copy these:

| Item | Why not |
|---|---|
| `workspace/.task/` | transient task state; some files carry host-specific paths |
| `workspace/.topsailai/skills/topsailai_agent_cluster` | a symlink into the source project, which does not exist on the secondary |
| `.state/` | runtime state; copying it makes the secondary believe it owns a session it does not |

`workspace/.topsailai/settings.yaml` is identical on both hosts, so leave it
alone unless the secondary genuinely needs a different setting.

### Rewrite the host-specific paths

`MEMORY.md` describes the primary host. Copying it verbatim gives the secondary
instructions that cannot be followed, such as a CLI path that does not exist
there. Rewrite these before the copy:

| Kind of reference | Action |
|---|---|
| workspace path | point at the secondary's own workspace |
| primary-only CLI or tool paths | state that the tool is primary-only, and name the local alternative |
| paths that do not exist on the secondary | remove, or rephrase so the absence is explicit |
| a rule that forbids using credentials on the secondary | replace it with the decision that authorized the copy |

The last row matters most. A credential-hygiene rule that says "credentials must
never leave the primary" contradicts the credentials now installed on the
secondary, and the agent would read that contradiction as a standing instruction.

### Verify the injection

Prove the launcher actually picks the file up instead of assuming it does:

```bash
cd <workspace>
<TopsailAI CLI directory>/topsailai_launch_agent --dry-run --non-interactive
```

The output must list the file under the context sources:

```text
[TopsailAI-Launcher] Auto context files: <workspace>/MEMORY.md
  auto: MEMORY.md
  [file] <workspace>/MEMORY.md
```

An empty context list means the file is in the wrong folder, or the gateway
`weixin.env`'s `TOPSAILAI_WEIXIN_WORKSPACE` points somewhere else. Check that
value before moving files around.

## Related documents

| Document | Content |
|---|---|
| `README.md` | why the bridge is built this way, and the design decisions behind it |
| `docs/PRD.md` | approved requirements and acceptance criteria |
| `docs/Contract.md` | the boundary between this bridge and the TopsailAI CLI |
| `docs/Environment_Variables.md` | every variable, its type, default, and use site |
| `deploy/topsailai-weixin.service` | the unit template that is installed |
| `config/weixin.env` | the operator settings that are sourced at startup |
