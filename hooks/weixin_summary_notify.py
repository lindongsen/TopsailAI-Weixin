#!/usr/bin/env python3
"""
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-12-23
Purpose: Tell the WeChat conversation the start and the outcome of a context summary.

TopsailAI fires the summary Hook Points around context summarization, as the two
layers `user2agent` and `agent2llm`. Each layer has four active points:
before_summary_generate, after_summary_apply, error_summary_generate and
error_summary_apply. The two after_summary_generate points are declared but not
enabled, so the "finished" notification comes from after_summary_apply, which
fires once the summary has been applied successfully.

These points do not pass the payload as keyword arguments. They dispatch a
`hook_context` object that holds the event name, the schema version, the
operation id and the metadata payload, so this Module is declared as
`main(*, hook_context)` and unwraps the payload itself.

The payload carries metadata only: schema_version, operation_id, point_name and
outcome, plus error_category and failed_stage on the error points and
partial_apply_possible on the apply error point. No summary body text exists in
the payload and none is forwarded; the message names the layer, the phase and
the classification so the operator can tell what happened without reading the
summary.

Two rules keep this safe:

1. The notice must never fail the summary. Every error is written to stderr and
   the Module returns normally, because an observation must not break the turn.
2. The bridge call is bounded to three seconds. The Hook Point has a five
   second aggregate deadline and an in-process Module cannot be preempted, so a
   slow bridge must not consume the whole budget.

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
from collections.abc import Mapping

DEFAULT_STATE_DIR = os.path.join(os.path.expanduser("~"), ".topsailai-weixin")
DEFAULT_TIMEOUT_MS = 15000
MAX_TIMEOUT_MS = 3000
MAX_TEXT_CHARS = 8000
TRUNCATION_MARKER = "\n[summary notice truncated for WeChat]"

SUMMARY_TAG = "[Summary]"
START_EMOJI = "🔄"
DONE_EMOJI = "✅"
FAILED_EMOJI = "❌"
UNKNOWN_LABEL = "unknown"

SUMMARY_LAYERS = frozenset({"user2agent", "agent2llm"})
SUMMARY_ACTIONS = frozenset({"generate", "apply"})
PHASE_OUTCOMES = {"before": "before", "after": "success", "error": "error"}


def _thaw(value):
    """Convert a framework snapshot or container into plain JSON-like values.

    The Hook Point hands a snapshot that may be a Mapping rather than an exact
    dict, so membership and item access must not assume a concrete type.

    Args:
        value: Any payload value, possibly a frozen Mapping or Sequence.

    Returns:
        The same value built from plain dicts and lists.
    """
    if isinstance(value, Mapping):
        return {key: _thaw(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_thaw(item) for item in value]
    return value


def _parse_point(point_name: str):
    """Parse one summary point name into its phase, action and layer.

    Args:
        point_name (str): The Hook Point name.

    Returns:
        tuple | None: (phase, action, layer), or None when the name is not a
            summary point or the phase and outcome disagree.
    """
    parts = point_name.split("__")
    if len(parts) != 4 or parts[0] != "hook" or parts[1] != "context":
        return None
    phase, token = parts[2], parts[3]
    if phase not in PHASE_OUTCOMES or not token.startswith("summary_"):
        return None
    action, _, layer = token[len("summary_"):].partition("_")
    if action not in SUMMARY_ACTIONS or layer not in SUMMARY_LAYERS:
        return None
    return phase, action, layer


def _payload(context: object) -> dict:
    """Return the validated metadata payload from one hook context.

    Args:
        context: The hook_context value the Hook Point passes.

    Returns:
        dict: The metadata payload, or an empty dict when it is unusable.
    """
    thawed = _thaw(context)
    if not isinstance(thawed, dict):
        return {}
    payload = thawed.get("payload")
    if isinstance(payload, dict):
        payload = dict(payload)
        event_name = thawed.get("event_name")
        if isinstance(event_name, str) and event_name:
            payload.setdefault("point_name", event_name)
        return payload
    return {}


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


def _phrase(phase: str, action: str) -> tuple:
    """Return the leading emoji and the wording for one summary phase.

    Args:
        phase (str): "before", "after", or "error".
        action (str): "generate" or "apply".

    Returns:
        tuple: (emoji, phrase).
    """
    if phase == "after":
        return DONE_EMOJI, f"{action} succeeded"
    if phase == "error":
        return FAILED_EMOJI, f"{action} failed"
    return START_EMOJI, f"{action} started"


def build_notice(payload: dict) -> str:
    """Return the English notice text for one payload, or "" to stay silent.

    Args:
        payload (dict): The summary hook payload.

    Returns:
        str: The notice text, or "" when this payload is not a summary point.
    """
    point_name = payload.get("point_name")
    if not isinstance(point_name, str):
        return ""
    parsed = _parse_point(point_name)
    if parsed is None:
        return ""
    phase, action, layer = parsed
    outcome = payload.get("outcome")
    if outcome != PHASE_OUTCOMES[phase]:
        return ""

    emoji, phrase = _phrase(phase, action)
    label = resolve_identity_label()
    parts = [f"outcome={outcome}"]
    if phase == "error":
        category = payload.get("error_category")
        stage = payload.get("failed_stage")
        parts.append(f"category={category or UNKNOWN_LABEL}")
        parts.append(f"stage={stage or UNKNOWN_LABEL}")
        if "partial_apply_possible" in payload:
            parts.append(f"partial_apply_possible={str(bool(payload['partial_apply_possible'])).lower()}")
    operation_id = payload.get("operation_id")
    if isinstance(operation_id, str) and operation_id:
        parts.append(f"op={operation_id}")
    return (
        f"{emoji} [{label}] {SUMMARY_TAG} {layer}: {phrase} "
        f"({', '.join(parts)})"
    )


def main(*, hook_context) -> dict:
    """Send one WeChat notice for a summary checkpoint.

    Args:
        hook_context: The hook context value the Hook Point passes, holding the
            event name and the metadata payload.

    Returns:
        dict: A small status record. Never raises: an observation must not
            break the summary.
    """
    try:
        payload = _payload(hook_context)
        if not payload:
            return {"sent": False, "reason": "no summary payload"}
        text = build_notice(payload)
        if not text:
            return {"sent": False, "reason": "not a summary point"}

        recipient = resolve_recipient()
        if not recipient:
            sys.stderr.write(
                "[weixin-summary-notify] no recipient configured; "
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
                f"[weixin-summary-notify] bridge socket {socket_path} does not exist; "
                "the weixin listener is not running\n"
            )
            return {"sent": False, "reason": "bridge socket missing"}
        except Exception as error:
            sys.stderr.write(
                f"[weixin-summary-notify] bridge call failed: "
                f"{type(error).__name__}: {error}\n"
            )
            return {"sent": False, "reason": "bridge call failed"}

        if not reply.get("ok"):
            sys.stderr.write(
                f"[weixin-summary-notify] not sent: {reply.get('error')}\n"
            )
            return {"sent": False, "reason": "bridge refused"}

        sys.stderr.write(f"[weixin-summary-notify] sent to {recipient}\n")
        return {"sent": True, "to": recipient}
    except Exception as error:
        sys.stderr.write(
            f"[weixin-summary-notify] unexpected failure: "
            f"{type(error).__name__}: {error}\n"
        )
        return {"sent": False, "reason": "unexpected failure"}


if __name__ == "__main__":
    sys.exit(0)
