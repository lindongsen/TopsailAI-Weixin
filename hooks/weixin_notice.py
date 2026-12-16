#!/usr/bin/env python3
'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-24
Purpose: Tell the WeChat conversation what input the agent is waiting for.

TopsailAI runs this script at three input checkpoints and passes the prompt in
TOPSAILAI_INPUT_TIPS: before one complete message
(TOPSAILAI_HOOK_SCRIPTS_BEFORE_INPUT_MESSAGE), before a yes/no confirmation
(TOPSAILAI_HOOK_SCRIPTS_BEFORE_INPUT_YES), and before a human decision
(TOPSAILAI_HOOK_SCRIPTS_BEFORE_INPUT_DECISION). The listener runs under systemd,
so the operator cannot see that prompt on a terminal; forwarding it to WeChat is
the only way to know the agent is waiting and what it wants.

Two rules make this safe:

1. The notice must not consume the pending-reply marker. The final answer still
   has to be delivered, so the bridge peeks at the marker instead of taking it.
   Consuming it here would silently drop the answer.
2. The notice must never fail the turn. Every error is written to stderr and the
   script exits 0, because an observation must not break the agent.

The message and confirmation checkpoints pass no tips, because their default
prompt is applied inside the input helpers after this hook already ran. The
decision checkpoint does pass the question, so the operator reads the actual
choice instead of a generic sentence. A blank value therefore falls back to a
generic sentence instead of sending an empty message, which the bridge would
reject.

This script is stdlib-only and does not import the listener package: it runs in a
separate process with a restricted environment, and the bridge socket is the only
contract between them.

Environment:
    TOPSAILAI_INPUT_TIPS: The prompt the agent is waiting for; often empty.
    TOPSAILAI_SESSION_ID: The agent's session id, forwarded to every hook by
        TopsailAI itself; used to read the agent's identity.
    TOPSAILAI_WEIXIN_STATE_DIR: Optional state directory override.
    TOPSAILAI_WEIXIN_BRIDGE_SOCKET: Optional socket path override.
    TOPSAILAI_WEIXIN_TIMEOUT_MS: Optional bridge timeout override.

The hook environment only forwards HOME, PYTHONPATH, PATH, HOSTNAME, SHELL and
the keys named in env_keys, so an override must be listed in env_keys to arrive.
TOPSAILAI_INPUT_TIPS, TOPSAILAI_SESSION_ID and TOPSAILAI_TASK_ID are always
forwarded by TopsailAI itself.

The notice is prefixed with the identity of the agent that is waiting, because
one WeChat conversation carries the Manager and every member. The identity comes
from the session metadata file TopsailAI writes for each agent process, resolved
through the nearest python ancestor of this hook. When it cannot be resolved the
label is "unknown" rather than a guess: a wrong label would make the operator
read a member's intermediate result as the Manager's answer.
'''


import json
import os
import socket
import sys

DEFAULT_STATE_DIR = os.path.join(os.path.expanduser("~"), ".topsailai-weixin")
DEFAULT_TIMEOUT_MS = 15000
MAX_TEXT_CHARS = 8000
TRUNCATION_MARKER = "\n[prompt truncated for WeChat]"
ACTION_EMOJI = "❓"
ACTION_TAG = "[Input needed]"
ACTION_PREFIX = f"{ACTION_EMOJI} {ACTION_TAG} "
UNKNOWN_LABEL = "unknown"
FALLBACK_SENTENCE = "The agent is waiting for your answer."
FALLBACK_TEXT = f"{ACTION_EMOJI} [{UNKNOWN_LABEL}] {ACTION_TAG} {FALLBACK_SENTENCE}"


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
    """Return the bridge timeout in seconds.

    Returns:
        float: Positive timeout, falling back to the default when invalid.
    """
    raw = os.environ.get("TOPSAILAI_WEIXIN_TIMEOUT_MS", "").strip()
    if not raw:
        return DEFAULT_TIMEOUT_MS / 1000.0
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_TIMEOUT_MS / 1000.0
    if value <= 0:
        return DEFAULT_TIMEOUT_MS / 1000.0
    return value / 1000.0


def read_comm(pid: int) -> str:
    """Return the process name of one pid, or an empty string when unreadable.

    Args:
        pid (int): Process id to inspect.

    Returns:
        str: The value of /proc/<pid>/comm, stripped, or "" on any error.
    """
    try:
        with open(f"/proc/{pid}/comm", "r", encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return ""


def read_ppid(pid: int) -> int:
    """Return the parent pid of one process, or 0 when unreadable.

    The stat file wraps the command name in parentheses and the name may itself
    contain spaces or parentheses, so the fields are split after the last ")".
    Field 4 of the remainder is ppid.

    Args:
        pid (int): Process id to inspect.

    Returns:
        int: The parent pid, or 0 on any error.
    """
    try:
        with open(f"/proc/{pid}/stat", "r", encoding="utf-8") as handle:
            raw = handle.read()
        return int(raw.rsplit(")", 1)[1].split()[1])
    except (OSError, IndexError, ValueError):
        return 0


def find_agent_pid(start_pid: int, max_hops: int = 12) -> int:
    """Return the nearest ancestor that is an agent interpreter, or 0.

    The hook is spawned through a shell, so the direct parent is /bin/sh and the
    agent is a grandparent. Only the nearest ancestor whose comm starts with
    "python" is accepted: the session metadata file is named with the agent's
    pid, so accepting a farther ancestor would read another session's metadata
    and label the notice with the wrong identity. Returning 0 is deliberate; the
    caller degrades to "unknown" rather than guessing.

    Args:
        start_pid (int): Pid to start walking upward from.
        max_hops (int): Maximum number of ancestors to inspect.

    Returns:
        int: The agent pid, or 0 when no ancestor qualifies.
    """
    pid = start_pid
    for _ in range(max_hops):
        pid = read_ppid(pid)
        if pid <= 1:
            return 0
        if read_comm(pid).startswith("python"):
            return pid
    return 0


def session_meta_dir() -> str:
    """Return the directory that holds TopsailAI's per-session metadata files.

    Returns:
        str: Absolute path of the session metadata directory.
    """
    return os.path.join(os.path.expanduser("~"), ".topsailai", "workspace", "task")


def resolve_identity_label() -> str:
    """Return the identity tag for this notice: manager, member:<name>, unknown.

    The identity is read from the session metadata file that TopsailAI writes for
    every agent process. The hook already receives TOPSAILAI_SESSION_ID because
    TopsailAI forwards it to every hook, so no unit change is needed.

    The metadata file name embeds the agent's pid, not the hook's pid, so the
    agent pid must be resolved by walking the ancestor chain. A missing file, an
    unreadable file, or an unknown role all degrade to "unknown": a wrong label
    is worse than no label, because the operator would attribute a member's
    intermediate result to the Manager.

    Returns:
        str: "manager", "member:<name>", or "unknown".
    """
    session_id = (os.environ.get("TOPSAILAI_SESSION_ID") or "").strip()
    if not session_id:
        return UNKNOWN_LABEL

    agent_pid = find_agent_pid(os.getpid())
    if not agent_pid:
        return UNKNOWN_LABEL

    meta_path = os.path.join(
        session_meta_dir(),
        f"{session_id}.{agent_pid}.session.meta",
    )
    try:
        with open(meta_path, "r", encoding="utf-8") as handle:
            meta = json.load(handle)
    except (OSError, ValueError):
        return UNKNOWN_LABEL

    role = meta.get("agent_role")
    if role == "manager":
        return "manager"
    if role == "worker":
        name = str(meta.get("agent_name") or "").replace("AIMember.", "").strip()
        if name:
            return f"member:{name}"
    return UNKNOWN_LABEL


def resolve_notice_text(raw_tips: str, label: str = UNKNOWN_LABEL) -> str:
    """Return the text to send, falling back when the prompt is blank.

    The message and confirmation checkpoints pass no tips, because their default
    prompt is applied inside the input helpers after this hook has already run.
    Sending an empty string would be rejected by the bridge, so a generic
    sentence is used instead: the operator still learns that the agent is
    waiting.

    The text is tagged with ACTION_PREFIX rather than the listener's status
    prefix, because this notice is not a report about the agent. It asks the
    operator to decide and type an answer, and a status tag would read as
    something that needs no reply.

    The identity tag sits between the emoji and the action tag. It carries
    information the emoji cannot: several agents share one WeChat conversation,
    so the operator must know whether the Manager or a named member is waiting.

    Args:
        raw_tips (str): The raw TOPSAILAI_INPUT_TIPS value.
        label (str): The identity tag, for example "manager" or "member:wx-ops".

    Returns:
        str: The prompt, or the fallback sentence when it is blank.
    """
    prefix = f"{ACTION_EMOJI} [{label}] {ACTION_TAG} "
    text = (raw_tips or "").strip()
    if not text:
        return f"{prefix}{FALLBACK_SENTENCE}"
    return f"{prefix}{text}"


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


def main() -> int:
    """Send the input prompt to the waiting WeChat conversation.

    Returns:
        int: Always 0. A hook failure must never fail the agent turn, so every
            problem is reported on stderr and swallowed.
    """
    label = resolve_identity_label()
    text = clamp_text(
        resolve_notice_text(os.environ.get("TOPSAILAI_INPUT_TIPS", ""), label)
    )
    socket_path = resolve_socket_path()
    timeout_s = resolve_timeout_s()

    try:
        reply = call_bridge(
            {"action": "notify_pending", "text": text},
            socket_path,
            timeout_s,
        )
    except FileNotFoundError:
        sys.stderr.write(
            f"[weixin-notice] bridge socket {socket_path} does not exist; "
            "the weixin listener is not running\n"
        )
        return 0
    except Exception as error:
        sys.stderr.write(
            f"[weixin-notice] bridge call failed: {type(error).__name__}: {error}\n"
        )
        return 0

    if not reply.get("ok"):
        sys.stderr.write(f"[weixin-notice] not sent: {reply.get('error')}\n")
        return 0

    if reply.get("sent"):
        sys.stderr.write(f"[weixin-notice] sent to {reply.get('to')}\n")
    else:
        sys.stderr.write(f"[weixin-notice] skipped: {reply.get('reason')}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
