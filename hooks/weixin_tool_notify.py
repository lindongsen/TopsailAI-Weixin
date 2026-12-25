#!/usr/bin/env python3
"""
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-12-21
Purpose: Tell the WeChat conversation when the agent starts a mutating tool call.

TopsailAI fires the tool-execute Hook Points around every tool call:
hook__aibase__before__tool_execute before the tool body runs,
hook__aibase__after__tool_execute after it returns, and
hook__aibase__error__tool_execute when it raises. This Module is pointed at by
TOPSAILAI_HOOK_POINTS and turns those observations into one English WeChat
message for the mutating actions of two tools:

- ai_team_tool-operate_task_pool: submit, btw, cancel notify after the call;
  wait notifies BEFORE the call, because wait blocks for a long time and the
  operator must learn that the agent started waiting, not that it finished.
  status, detail and list_members are queries and never notify.
- ac_tool-execute_ac_command: start, stop, btw and send notify after the call.
  Every read-only command (list, logs, info, messages, show, profile, ...)
  never notifies.

The message carries metadata only: the tool name, the action, the member or
task id, and the endpoint and resource of an ac command. Message text is never
copied into WeChat, because the hook payload is bounded and masked for audit,
not for forwarding. One exception is the launch task of an ac start: the
operator cannot otherwise tell which task was launched, so a bounded one-line
summary (at most TASK_SUMMARY_CHARS characters, whitespace collapsed) is
included, and the full task body is still never forwarded. The compatibility
resource positional of start is never printed, because the CLI ignores it and
the word "ignored" reads like the command was ignored. The launch profile ID is
never printed either: the Cluster mints it as an opaque resource ID, which names
nothing to the operator and cannot be resolved to the readable profile name from
the argv the hook receives.

A Module (not a Script) is the right form here: it receives the payload
directly as keyword arguments and runs in the agent process, so it reads the
agent environment without env_keys forwarding and needs no dependency on the
tool-execute script bridge.

Two rules keep this safe:

1. The notice must never fail the tool call. Every error is written to stderr
   and the Module returns normally, because an observation must not break the
   agent.
2. The bridge call is bounded to three seconds. The Hook Point has a five
   second aggregate deadline and an in-process Module cannot be preempted, so
   a slow bridge must not consume the whole budget.

This Module is stdlib-only and does not import the listener package: the bridge
socket is the only contract between them.

Environment:
    TOPSAILAI_SESSION_ID: The agent's session id, used to read its identity.
    TOPSAILAI_AGENT_NAME: Fallback identity when the session metadata is absent.
    TOPSAILAI_WEIXIN_ALLOWED_USERS: The operator is its first entry.
    TOPSAILAI_WEIXIN_NOTIFY_RECIPIENT: Optional explicit recipient override.
    TOPSAILAI_WEIXIN_STATE_DIR: Optional state directory override.
    TOPSAILAI_WEIXIN_BRIDGE_SOCKET: Optional socket path override.
    TOPSAILAI_WEIXIN_TIMEOUT_MS: Optional bridge timeout override.
"""

import json
import os
import socket
import sys

DEFAULT_STATE_DIR = os.path.join(os.path.expanduser("~"), ".topsailai-weixin")
DEFAULT_TIMEOUT_MS = 15000
MAX_TIMEOUT_MS = 3000
MAX_TEXT_CHARS = 8000
TRUNCATION_MARKER = "\n[tool notice truncated for WeChat]"

# A launch task is summarized on one line so the operator can tell which task
# was started. The full body is never forwarded, and the summary is bounded so
# a long task cannot dominate the message.
TASK_SUMMARY_CHARS = 80
TASK_SUMMARY_ELLIPSIS = "..."

TASK_POOL_TOOL = "ai_team_tool-operate_task_pool"
AC_TOOL = "ac_tool-execute_ac_command"

TASK_POOL_BEFORE_ACTIONS = frozenset({"wait"})
TASK_POOL_AFTER_ACTIONS = frozenset({"submit", "btw", "cancel"})
AC_MUTATING_COMMANDS = frozenset({"start", "stop", "btw", "send"})

# The Cluster mints every resource ID with this prefix. A launch profile ID is
# such a resource ID, so it names nothing to the operator and is never printed.
CLUSTER_RESOURCE_PREFIX = "res_"

# Options that consume the next argv element as their value. The command word
# is not always argv[0]: a global option such as --json or -c may precede it,
# and its value must not be mistaken for the command.
AC_VALUE_OPTIONS = frozenset({
    "--auth-mode", "--endpoint", "--endpoint-token", "--event-types",
    "--exclude-event-types", "--folder", "--generation", "--limit", "--lines",
    "--max-bytes", "--max-chars", "--max-events", "--max-tokens", "--profile",
    "--profile-revision", "--server-profile", "--server-url", "--session",
    "--task", "--token", "--wait-timeout-ms", "-c", "-n", "-s", "-t",
})

NOTICE_EMOJI = "🛠️"
WAIT_EMOJI = "⏳"
NOTICE_TAG = "[Tool call]"
UNKNOWN_LABEL = "unknown"
WAIT_SENTENCE = "waiting for a task message"


def _phase(payload: dict) -> str:
    """Identify the tool lifecycle phase from its point-specific metadata.

    Args:
        payload (dict): The Hook Point payload.

    Returns:
        str: "error", "after", or "before".
    """
    if "error_category" in payload:
        return "error"
    if "duration_sec" in payload:
        return "after"
    return "before"


def _argument_values(payload: dict) -> dict:
    """Return the bounded argument mapping, or an empty dict when absent.

    Args:
        payload (dict): The Hook Point payload.

    Returns:
        dict: The argument values, never None.
    """
    values = payload.get("argument_values")
    return values if isinstance(values, dict) else {}


def _task_pool_action(values: dict) -> str:
    """Return the operate_task_pool action name, or an empty string.

    Args:
        values (dict): The argument values.

    Returns:
        str: The action, lowercased and stripped, or "".
    """
    action = values.get("action")
    if not isinstance(action, str):
        return ""
    return action.strip().lower()


def _ac_argv(values: dict) -> list:
    """Return the ac argv list, decoding a JSON array string when needed.

    Args:
        values (dict): The argument values.

    Returns:
        list: The argv elements, or an empty list when unusable.
    """
    argv = values.get("argv")
    if isinstance(argv, str):
        text = argv.strip()
        if not text.startswith("["):
            return []
        try:
            argv = json.loads(text)
        except (ValueError, TypeError):
            return []
    if not isinstance(argv, list):
        return []
    return [item for item in argv if isinstance(item, str)]


def _ac_command(argv: list) -> str:
    """Return the ac command word, skipping option values.

    Args:
        argv (list): The ac argv list.

    Returns:
        str: The command word, lowercased, or "".
    """
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg in AC_VALUE_OPTIONS:
            index += 2
            continue
        if arg.startswith("-"):
            index += 1
            continue
        return arg.strip().lower()
    return ""


def _ac_command_index(argv: list, command: str) -> int:
    """Return the index of the command word, skipping option values.

    A plain list.index would also match a command word that happens to be an
    option value, such as a task text of "start", so the walk skips option
    values the same way _ac_command does.

    Args:
        argv (list): The ac argv list.
        command (str): The command word to find.

    Returns:
        int: The 0-based index, or -1 when the command word is absent.
    """
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg in AC_VALUE_OPTIONS:
            index += 2
            continue
        if arg.startswith("-"):
            index += 1
            continue
        if arg.strip().lower() == command:
            return index
        index += 1
    return -1


def _ac_positionals(argv: list, command: str) -> list:
    """Return the positional values that follow one ac command.

    Args:
        argv (list): The ac argv list.
        command (str): The command word to start after.

    Returns:
        list: Positional values, excluding option values.
    """
    index = _ac_command_index(argv, command)
    if index < 0:
        return []
    index += 1
    positionals = []
    while index < len(argv):
        arg = argv[index]
        if arg in AC_VALUE_OPTIONS:
            index += 2
            continue
        if arg.startswith("-"):
            index += 1
            continue
        positionals.append(arg)
        index += 1
    return positionals


def _short_id(value) -> str:
    """Return a compact task id for the message.

    Args:
        value: A task id, short id, or numeric string.

    Returns:
        str: The id as text, or "" when absent.
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        return str(int(value))
    if isinstance(value, str):
        return value.strip()
    return ""


def _task_ids(values: dict, key: str) -> list:
    """Return a list of task ids from one argument.

    Args:
        values (dict): The argument values.
        key (str): The argument name, "task_id" or "task_ids".

    Returns:
        list: Non-empty id strings.
    """
    raw = values.get(key)
    if isinstance(raw, str):
        text = raw.strip()
        if text.startswith("["):
            try:
                raw = json.loads(text)
            except (ValueError, TypeError):
                raw = [text]
        else:
            raw = [text]
    if not isinstance(raw, list):
        raw = [raw]
    ids = []
    for item in raw:
        text = _short_id(item)
        if text:
            ids.append(text)
    return ids


def _submit_members(values: dict) -> list:
    """Return the member ids of a submit request list.

    Args:
        values (dict): The argument values.

    Returns:
        list: Member ids, in request order.
    """
    raw = values.get("requests")
    if isinstance(raw, str):
        text = raw.strip()
        if not text.startswith("["):
            return []
        try:
            raw = json.loads(text)
        except (ValueError, TypeError):
            return []
    if not isinstance(raw, list):
        return []
    members = []
    for item in raw:
        if isinstance(item, dict):
            member = item.get("member_id")
            if isinstance(member, str) and member.strip():
                members.append(member.strip())
    return members


def _task_pool_summary(action: str, values: dict) -> str:
    """Return the metadata-only summary of one operate_task_pool call.

    Args:
        action (str): The action name.
        values (dict): The argument values.

    Returns:
        str: A short English summary.
    """
    if action == "submit":
        members = _submit_members(values)
        count = len(members)
        if count == 0:
            return "submit a task"
        if count == 1:
            return f"submit 1 task to {members[0]}"
        return f"submit {count} tasks to {', '.join(members)}"
    if action == "wait":
        return WAIT_SENTENCE
    if action == "btw":
        ids = _task_ids(values, "task_id")
        return f"btw task {', '.join(ids)}" if ids else "btw a task"
    if action == "cancel":
        ids = _task_ids(values, "task_ids")
        return f"cancel task {', '.join(ids)}" if ids else "cancel a task"
    return action


def _ac_options(argv: list, command: str) -> dict:
    """Return the option values that follow one ac command.

    The walk skips option values the same way _ac_command does, so a task text
    that happens to contain "--folder" is never read as an option.

    Args:
        argv (list): The ac argv list.
        command (str): The command word to start after.

    Returns:
        dict: Option name to its value, for the options that carry one.
    """
    index = _ac_command_index(argv, command)
    if index < 0:
        return {}
    index += 1
    options = {}
    while index < len(argv):
        arg = argv[index]
        if arg in AC_VALUE_OPTIONS:
            if index + 1 < len(argv):
                options[arg] = argv[index + 1]
            index += 2
            continue
        if arg.startswith("-"):
            index += 1
            continue
        index += 1
    return options


def _one_line(text: str) -> str:
    """Collapse every whitespace run in a field to a single space.

    This mirrors listener/chat_format.py::one_line. The Module is stdlib-only
    and does not import the listener package, so the rule is restated here
    rather than imported: a task body can contain newlines, and a field may
    never introduce a line of its own into the message.

    Args:
        text (str): The raw field value.

    Returns:
        str: The value on one line, with runs of whitespace collapsed.
    """
    return " ".join(text.split())


def _short_folder(path: str) -> str:
    """Reduce a folder path to its last two components.

    This mirrors listener/chat_format.py::short_workspace, for the same reason:
    a full absolute path wraps on a phone, and the trailing components are what
    identify the project. The leading marker keeps it obvious that the path was
    shortened rather than being the whole path.

    Args:
        path (str): The folder path from the argv.

    Returns:
        str: The shortened path, or an empty string when none was given.
    """
    if not path:
        return ""
    parts = [part for part in path.split("/") if part]
    if len(parts) <= 2:
        return path
    return ".../" + "/".join(parts[-2:])


def _task_summary(text: str) -> str:
    """Return a bounded one-line summary of a launch task.

    The full task body is never forwarded: it can be long or private. A short
    summary is enough for the operator to tell which task was launched.

    Args:
        text (str): The raw task text.

    Returns:
        str: The summary, or an empty string when there is no task text.
    """
    collapsed = _one_line(text)
    if not collapsed:
        return ""
    if len(collapsed) <= TASK_SUMMARY_CHARS:
        return collapsed
    keep = TASK_SUMMARY_CHARS - len(TASK_SUMMARY_ELLIPSIS)
    return collapsed[:keep].rstrip() + TASK_SUMMARY_ELLIPSIS


def _start_summary(argv: list, positionals: list) -> str:
    """Return the summary of one ac start, naming what it launches.

    The second positional of start is a compatibility resource identifier the
    CLI ignores, so it is never printed: the word "ignored" reads like the
    command was ignored. What identifies the launch is the endpoint, the folder,
    the launch profile, and a bounded summary of the task. The launch profile is
    named only when the caller passed a readable name: the Cluster mints its
    launch profile ID as an opaque resource ID, which names nothing to the
    operator and cannot be resolved to the readable profile name from the argv
    the hook receives, so it is never printed. The facts are laid out as a short
    block, the same shape listener/cluster_list.py uses, because one line of
    them wraps into unreadable fragments on a phone.

    Args:
        argv (list): The ac argv list.
        positionals (list): The positional values that follow start.

    Returns:
        str: A short English summary, possibly spanning a few lines.
    """
    options = _ac_options(argv, "start")
    header = "start"
    if positionals:
        header += " " + positionals[0]

    detail = []
    folder = _short_folder(options.get("--folder", ""))
    if folder:
        detail.append(folder)
    profile = options.get("--profile", "")
    if profile and not profile.startswith(CLUSTER_RESOURCE_PREFIX):
        detail.append(f"profile {profile}")

    lines = [header]
    if detail:
        lines.append("   " + " · ".join(detail))

    task = options.get("--task", "")
    if not task and len(positionals) >= 3:
        task = positionals[2]
    if task == "-":
        lines.append("   task from stdin")
    else:
        summary = _task_summary(task)
        if summary:
            lines.append(f"   task: {summary}")
    return "\n".join(lines)


def _ac_summary(command: str, argv: list) -> str:
    """Return the metadata-only summary of one ac command.

    Args:
        command (str): The command word.
        argv (list): The ac argv list.

    Returns:
        str: A short English summary.
    """
    positionals = _ac_positionals(argv, command)
    if command == "start":
        return _start_summary(argv, positionals)
    parts = [command]
    if len(positionals) >= 1:
        parts.append(positionals[0])
    if len(positionals) >= 2:
        parts.append(positionals[1])
    return " ".join(parts)


def resolve_identity_label() -> str:
    """Return the identity tag for this notice: manager, member:<name>, unknown.

    The Module runs in the agent process, so the session metadata file is named
    with this process id. A missing or unreadable file degrades to the agent
    name from the environment, and then to "unknown": a wrong label is worse
    than no label.

    Returns:
        str: "manager", "member:<name>", or "unknown".
    """
    session_id = (os.environ.get("TOPSAILAI_SESSION_ID") or "").strip()
    if session_id:
        meta_path = os.path.join(
            os.path.expanduser("~"),
            ".topsailai",
            "workspace",
            "task",
            f"{session_id}.{os.getpid()}.session.meta",
        )
        try:
            with open(meta_path, "r", encoding="utf-8") as handle:
                meta = json.load(handle)
        except (OSError, ValueError):
            meta = {}
        role = meta.get("agent_role")
        if role == "manager":
            return "manager"
        if role == "worker":
            name = str(meta.get("agent_name") or "").replace("AIMember.", "").strip()
            if name:
                return f"member:{name}"

    name = (os.environ.get("TOPSAILAI_AGENT_NAME") or "").strip()
    if name:
        return name.replace("AIMember.", "")
    return UNKNOWN_LABEL


def resolve_recipient() -> str:
    """Return the WeChat recipient for the notice.

    An explicit override wins; otherwise the configured operator is the first
    entry of TOPSAILAI_WEIXIN_ALLOWED_USERS. An empty value means no recipient
    is configured and the notice is skipped rather than guessed.

    Returns:
        str: The recipient id, or "" when none is configured.
    """
    override = (os.environ.get("TOPSAILAI_WEIXIN_NOTIFY_RECIPIENT") or "").strip()
    if override:
        return override
    allowed = (os.environ.get("TOPSAILAI_WEIXIN_ALLOWED_USERS") or "").strip()
    if not allowed:
        return ""
    for item in allowed.replace(";", ",").split(","):
        if item.strip():
            return item.strip()
    return ""


def resolve_socket_path() -> str:
    """Return the bridge socket path from the environment or the default.

    Returns:
        str: Absolute path of the bridge socket.
    """
    state_dir = os.environ.get("TOPSAILAI_WEIXIN_STATE_DIR") or DEFAULT_STATE_DIR
    return (
        os.environ.get("TOPSAILAI_WEIXIN_BRIDGE_SOCKET")
        or os.path.join(state_dir, "bridge.sock")
    )


def resolve_timeout_s() -> float:
    """Return the bridge timeout in seconds, capped for the hook deadline.

    Returns:
        float: Positive timeout, never above MAX_TIMEOUT_MS.
    """
    raw = os.environ.get("TOPSAILAI_WEIXIN_TIMEOUT_MS", "").strip()
    value = DEFAULT_TIMEOUT_MS
    if raw:
        try:
            parsed = int(raw)
        except ValueError:
            parsed = 0
        if parsed > 0:
            value = parsed
    return min(value, MAX_TIMEOUT_MS) / 1000.0


def clamp_text(text: str) -> str:
    """Keep the text within the bridge limit without losing the marker.

    Args:
        text (str): The notice text.

    Returns:
        str: The original text, or a truncated copy with a marker.
    """
    if len(text) <= MAX_TEXT_CHARS:
        return text
    keep = MAX_TEXT_CHARS - len(TRUNCATION_MARKER)
    return text[:keep] + TRUNCATION_MARKER


def call_bridge(payload: dict, socket_path: str, timeout_s: float) -> dict:
    """Send one JSON request to the bridge and return its JSON reply.

    Args:
        payload (dict): The request body, including an "action" key.
        socket_path (str): Absolute path of the bridge socket.
        timeout_s (float): Socket timeout in seconds.

    Returns:
        dict: The decoded reply.

    Raises:
        OSError: When the socket is missing or unreachable.
        ValueError: When the reply is empty or not valid JSON.
    """
    request = json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n"

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout_s)
        sock.connect(socket_path)
        sock.sendall(request)

        chunks = []
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
            if b"\n" in chunk:
                break

    raw = b"".join(chunks).split(b"\n", 1)[0]
    if not raw:
        raise ValueError("bridge returned an empty reply")
    return json.loads(raw.decode("utf-8"))


def build_notice(payload: dict) -> str:
    """Return the English notice text for one payload, or "" to stay silent.

    Args:
        payload (dict): The Hook Point payload.

    Returns:
        str: The notice text, or "" when this call must not notify.
    """
    tool_name = payload.get("tool_name")
    if not isinstance(tool_name, str):
        return ""
    phase = _phase(payload)
    if phase == "error":
        return ""
    values = _argument_values(payload)
    label = resolve_identity_label()

    if tool_name == TASK_POOL_TOOL:
        action = _task_pool_action(values)
        if phase == "before":
            if action not in TASK_POOL_BEFORE_ACTIONS:
                return ""
            emoji = WAIT_EMOJI
        else:
            if action not in TASK_POOL_AFTER_ACTIONS:
                return ""
            emoji = NOTICE_EMOJI
        summary = _task_pool_summary(action, values)
        return f"{emoji} [{label}] {NOTICE_TAG} operate_task_pool {summary}"

    if tool_name == AC_TOOL:
        if phase == "before":
            return ""
        argv = _ac_argv(values)
        command = _ac_command(argv)
        if command not in AC_MUTATING_COMMANDS:
            return ""
        summary = _ac_summary(command, argv)
        return f"{NOTICE_EMOJI} [{label}] {NOTICE_TAG} ac {summary}"

    return ""


def main(**payload) -> dict:
    """Send one WeChat notice for a mutating tool call.

    Args:
        **payload: The Hook Point payload.

    Returns:
        dict: A small status record. Never raises: an observation must not
            break the tool call.
    """
    try:
        text = build_notice(payload)
        if not text:
            return {"sent": False, "reason": "not a mutating call"}

        recipient = resolve_recipient()
        if not recipient:
            sys.stderr.write(
                "[weixin-tool-notify] no recipient configured; "
                "set TOPSAILAI_WEIXIN_ALLOWED_USERS or "
                "TOPSAILAI_WEIXIN_NOTIFY_RECIPIENT\n"
            )
            return {"sent": False, "reason": "no recipient"}

        socket_path = resolve_socket_path()
        timeout_s = resolve_timeout_s()
        try:
            reply = call_bridge(
                {"action": "send", "to": recipient, "text": clamp_text(text)},
                socket_path,
                timeout_s,
            )
        except FileNotFoundError:
            sys.stderr.write(
                f"[weixin-tool-notify] bridge socket {socket_path} does not exist; "
                "the weixin listener is not running\n"
            )
            return {"sent": False, "reason": "bridge socket missing"}
        except Exception as error:
            sys.stderr.write(
                f"[weixin-tool-notify] bridge call failed: "
                f"{type(error).__name__}: {error}\n"
            )
            return {"sent": False, "reason": "bridge call failed"}

        if not reply.get("ok"):
            sys.stderr.write(
                f"[weixin-tool-notify] not sent: {reply.get('error')}\n"
            )
            return {"sent": False, "reason": "bridge refused"}

        sys.stderr.write(f"[weixin-tool-notify] sent to {recipient}\n")
        return {"sent": True, "to": recipient}
    except Exception as error:
        sys.stderr.write(
            f"[weixin-tool-notify] unexpected failure: "
            f"{type(error).__name__}: {error}\n"
        )
        return {"sent": False, "reason": "unexpected failure"}


if __name__ == "__main__":
    sys.exit(0)
