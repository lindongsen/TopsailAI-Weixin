#!/usr/bin/env python3
'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-24
Purpose: Send a TopsailAI final answer back to the WeChat conversation that asked.

TopsailAI runs this script after every final answer through
TOPSAILAI_HOOK_SCRIPTS_POST_FINAL_ANSWER and passes the answer in
TOPSAILAI_FINAL_ANSWER.

The hook must not guess a recipient. Most turns are started from a terminal, not
from WeChat, so sending every answer to whoever last messaged the bot would spam
that person. The listener records the conversation that is actually waiting for a
reply, and the bridge reads that marker without consuming it, so the manager and
every member can each deliver their own answer instead of competing for one
recipient. When nothing is pending the bridge addresses the configured operator.

This script is stdlib-only and does not import the listener package: it runs in a
separate process with a restricted environment, and the bridge socket is the only
contract between them.

Environment:
    TOPSAILAI_FINAL_ANSWER: The answer text, or a JSON message object.
    TOPSAILAI_TASK_ID: Set for a member, absent for the manager; identifies the
        sender so two agents do not overwrite each other's delivery.
    TOPSAILAI_WEIXIN_STATE_DIR: Optional state directory override.
    TOPSAILAI_WEIXIN_BRIDGE_SOCKET: Optional socket path override.
    TOPSAILAI_WEIXIN_TIMEOUT_MS: Optional bridge timeout override.

The hook environment only forwards HOME, PYTHONPATH, PATH, HOSTNAME, SHELL and
the keys named in env_keys, so an override must be listed in env_keys to arrive.
TOPSAILAI_TASK_ID is forwarded by default, so the sender identity needs no
configuration change.
'''

import json
import os
import socket
import sys

DEFAULT_STATE_DIR = os.path.join(os.path.expanduser("~"), ".topsailai-weixin")
DEFAULT_TIMEOUT_MS = 15000
MAX_TEXT_CHARS = 8000
TRUNCATION_MARKER = "\n[answer truncated for WeChat]"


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


def extract_text(raw_answer: str) -> str:
    """Extract plain text from the value TopsailAI passes to the hook.

    TopsailAI serialises the last message with safe_json_dump, which returns a
    plain string unchanged but renders a message object as JSON. Both shapes
    occur, so both are handled.

    Args:
        raw_answer (str): The raw TOPSAILAI_FINAL_ANSWER value.

    Returns:
        str: The answer text, or an empty string when nothing is sendable.
    """
    if not raw_answer:
        return ""

    text = raw_answer.strip()
    if not text:
        return ""

    if text[0] in "{[":
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return text
        return _text_from_message(parsed)

    return text


def _text_from_message(parsed: object) -> str:
    """Extract text from a decoded message object.

    Args:
        parsed (object): The decoded JSON value.

    Returns:
        str: The message content, or an empty string when absent.
    """
    if isinstance(parsed, str):
        return parsed.strip()
    if not isinstance(parsed, dict):
        return ""

    content = parsed.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict) and isinstance(part.get("text"), str):
                parts.append(part["text"])
        return "\n".join(parts).strip()
    return ""


def clamp_text(text: str) -> str:
    """Keep the text within the bridge limit without losing the marker.

    Args:
        text (str): The answer text.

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



def resolve_agent_id() -> str:
    """Return a stable identity for the agent that produced this answer.

    The bridge needs to tell one agent from another so the manager and every
    member can each deliver their own answer, and so one agent cannot deliver
    the identical answer twice. Two signals are available, and neither is
    invented:

    - ``TOPSAILAI_TASK_ID`` is set for a member and absent for the manager.
      ``hook_tool.build_cmd_parameters`` already forwards it to every hook
      child, so it arrives with no configuration change.
    - ``TOPSAILAI_AGENT_NAME`` names the agent, but it is not in the hook's
      forwarded keys. It is read from the nearest ancestor process that has it,
      which is the agent process that spawned this hook.

    ``TOPSAILAI_AGENT_ROLE`` is deliberately not used: it is empty for both the
    manager and a member, so it cannot distinguish them.

    Returns:
        str: The agent identity, never empty.
    """
    task_id = os.environ.get("TOPSAILAI_TASK_ID", "").strip()
    name = os.environ.get("TOPSAILAI_AGENT_NAME", "").strip() or _ancestor_agent_name()
    if task_id:
        return f"{name or 'member'}:{task_id}"
    return name or "manager"


def _ancestor_agent_name() -> str:
    """Read the agent name from the nearest ancestor process that carries it.

    The hook runs in a child process whose environment is rebuilt from a small
    allowlist, so the agent's own name is not inherited. The spawning agent
    process still has it, and walking the parent chain is the only way to read
    it without changing the upstream launcher.

    Returns:
        str: The ancestor's agent name, or an empty string when none is found.
    """
    pid = os.getpid()
    for _ in range(8):
        try:
            with open(f"/proc/{pid}/stat", "r", encoding="utf-8") as handle:
                ppid = int(handle.read().split(") ", 1)[1].split()[1])
        except (OSError, IndexError, ValueError):
            return ""
        if ppid <= 1:
            return ""
        name = _read_env_value(ppid, "TOPSAILAI_AGENT_NAME")
        if name:
            return name
        pid = ppid
    return ""


def _read_env_value(pid: int, key: str) -> str:
    """Read one variable from a process environment.

    Args:
        pid (int): The process to read.
        key (str): The variable name.

    Returns:
        str: The value, or an empty string when absent or unreadable.
    """
    try:
        with open(f"/proc/{pid}/environ", "rb") as handle:
            raw = handle.read()
    except OSError:
        return ""
    prefix = key.encode("utf-8") + b"="
    for item in raw.split(b"\0"):
        if item.startswith(prefix):
            return item[len(prefix):].decode("utf-8", "replace").strip()
    return ""


def main() -> int:
    """Send the final answer to the pending WeChat conversation.

    Returns:
        int: Always 0. A hook failure must never fail the agent turn, so every
            problem is reported on stderr and swallowed.
    """
    text = extract_text(os.environ.get("TOPSAILAI_FINAL_ANSWER", ""))
    if not text:
        return 0

    socket_path = resolve_socket_path()
    timeout_s = resolve_timeout_s()

    try:
        reply = call_bridge(
            {
                "action": "reply_agent",
                "text": clamp_text(text),
                "agent_id": resolve_agent_id(),
            },
            socket_path,
            timeout_s,
        )
    except FileNotFoundError:
        sys.stderr.write(
            f"[weixin-reply] bridge socket {socket_path} does not exist; "
            "the weixin listener is not running\n"
        )
        return 0
    except Exception as error:
        sys.stderr.write(
            f"[weixin-reply] bridge call failed: {type(error).__name__}: {error}\n"
        )
        return 0

    if not reply.get("ok"):
        sys.stderr.write(f"[weixin-reply] not sent: {reply.get('error')}\n")
        return 0

    if reply.get("sent"):
        sys.stderr.write(f"[weixin-reply] sent to {reply.get('to')}\n")
    else:
        sys.stderr.write(f"[weixin-reply] skipped: {reply.get('reason')}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
