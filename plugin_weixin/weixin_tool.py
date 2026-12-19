'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-24
Purpose: Weixin (WeChat iLink Bot) tools for the TopsailAI agent.

The tools never talk to WeChat directly. They talk to a local bridge socket
owned by the weixin listener process, which is the single owner of the bot
token and of the getupdates long-poll cursor. Keeping one owner avoids two
processes competing for the same cursor, and keeps this module free of any
third-party dependency.

This module must not perform any I/O at import time. The tool loader imports
every module in the plugin folder before it checks whether the module is
enabled, so an import-time connection would open even when the operator never
opted in.
'''

import json

try:
    from . import weixin_bridge
except ImportError:  # Loaded as a top-level module, as the unit tests do.
    import weixin_bridge

DEFAULT_STATE_DIR = weixin_bridge.DEFAULT_STATE_DIR
DEFAULT_TIMEOUT_MS = weixin_bridge.DEFAULT_TIMEOUT_MS
MAX_RECENT_LIMIT = 50

# The socket resolution, the wire call and the failure wording are shared with
# the mid-turn reply tool, so they live in weixin_bridge and are re-exported
# here under the names this module has always used.
BridgeConfig = weixin_bridge.BridgeConfig
_load_config = weixin_bridge.load_config
_call_bridge = weixin_bridge.call_bridge
_describe_failure = weixin_bridge.describe_failure


def send(to: str, text: str) -> str:
    """Send a text message to a WeChat user through the local weixin bridge.

    Use this to reply to someone who has messaged the bot. The bridge needs a
    recent inbound message from that user, because WeChat routes a reply with a
    per-conversation context token that only an inbound message provides. A
    user who has never messaged the bot cannot be contacted.

    Args:
        to (str): The WeChat user id, for example
            "user-id@im.wechat". Call weixin_tool-recent to find it.
        text (str): The message text. Text longer than 2000 characters is split
            into several messages by the bridge.

    Returns:
        str: "ok" when the message was accepted, otherwise "error: <reason>".
    """
    if not isinstance(to, str) or not to.strip():
        return "error: parameter 'to' must be a non-empty WeChat user id"
    if not isinstance(text, str) or not text.strip():
        return "error: parameter 'text' must be a non-empty string"

    config = _load_config()
    payload = {"action": "send", "to": to.strip(), "text": text}

    try:
        reply = _call_bridge(payload, config)
    except Exception as error:
        return _describe_failure(error, config)

    if reply.get("ok"):
        return "ok"

    reason = reply.get("error") or "unknown bridge error"
    return f"error: {reason}"


def send_media(
    to: str, media_path: str, kind: str, fallback_as_file: bool = True
) -> str:
    """Send one local image, video, voice message, or file through WeChat.

    The source must be an absolute path inside a directory approved by the
    listener. File fallback defaults on: voice is converted to MP3 and sent
    as a file, while image and video retry their unchanged source as a file
    after an observable native-send failure.

    Args:
        to (str): WeChat user id obtained from weixin_tool-recent.
        media_path (str): Absolute path to the local source file.
        kind (str): One of image, video, voice, or file.
        fallback_as_file (bool): Enable file fallback for every media kind.
            Defaults to true.

    Returns:
        str: "ok" when WeChat accepted the message, otherwise
            "error: <reason>".
    """
    if not isinstance(to, str) or not to.strip():
        return "error: parameter 'to' must be a non-empty WeChat user id"
    if not isinstance(media_path, str) or not media_path.strip():
        return "error: parameter 'media_path' must be a non-empty absolute path"
    if kind not in {"image", "video", "voice", "file"}:
        return "error: parameter 'kind' must be image, video, voice, or file"
    if not isinstance(fallback_as_file, bool):
        return "error: parameter 'fallback_as_file' must be a boolean"

    config = _load_config()
    try:
        reply = weixin_bridge.send_media(
            to.strip(),
            media_path.strip(),
            kind,
            config,
            fallback_as_file=fallback_as_file,
        )
    except Exception as error:
        return _describe_failure(error, config)
    if reply.get("ok"):
        return "ok"
    reason = reply.get("error") or "unknown bridge error"
    return f"error: {reason}"


def recent(limit: int = 10) -> str:
    """List recent inbound WeChat messages known to the local weixin bridge.

    Use this to see who has messaged the bot and what they said, and to obtain
    the user id needed by weixin_tool-send.

    Args:
        limit (int): How many recent messages to return, from 1 to 50.
            Defaults to 10.

    Returns:
        str: A JSON array of messages, each with user_id, text, type and
            timestamp_ms, or "error: <reason>".
    """
    try:
        limit_value = int(limit)
    except (TypeError, ValueError):
        return "error: parameter 'limit' must be an integer"

    if limit_value < 1 or limit_value > MAX_RECENT_LIMIT:
        return f"error: parameter 'limit' must be between 1 and {MAX_RECENT_LIMIT}"

    config = _load_config()
    payload = {"action": "recent", "limit": limit_value}

    try:
        reply = _call_bridge(payload, config)
    except Exception as error:
        return _describe_failure(error, config)

    if not reply.get("ok"):
        reason = reply.get("error") or "unknown bridge error"
        return f"error: {reason}"

    messages = reply.get("messages") or []
    return json.dumps(messages, ensure_ascii=False)


def status() -> str:
    """Report whether the local weixin bridge is running and logged in.

    Use this before sending when a previous call failed, to tell a missing
    listener apart from an expired WeChat session.

    Returns:
        str: A JSON object with running, logged_in, account_id, last_error and
            has_pending_reply, or "error: <reason>".
    """
    config = _load_config()
    payload = {"action": "status"}

    try:
        reply = _call_bridge(payload, config)
    except Exception as error:
        return _describe_failure(error, config)

    if not reply.get("ok"):
        reason = reply.get("error") or "unknown bridge error"
        return f"error: {reason}"

    summary = {
        "running": True,
        "logged_in": bool(reply.get("logged_in")),
        "account_id": reply.get("account_id") or "",
        "last_error": reply.get("last_error") or "",
        # Presence only. The user id stays in the listener, because a status
        # read must not disclose who is talking to the bot.
        "has_pending_reply": bool(reply.get("has_pending_reply")),
    }
    return json.dumps(summary, ensure_ascii=False)


TOOLS = dict(
    send=send,
    send_media=send_media,
    recent=recent,
    status=status,
)

TOOLS_INFO = {
    "send": {
        "type": "function",
        "function": {
            "name": "weixin_tool-send",
            "description": (
                "Send a text message to a WeChat user through the local weixin "
                "bridge. Only users who have messaged the bot recently can be "
                "reached, because WeChat requires a per-conversation context "
                "token supplied by an inbound message."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "to": {
                        "type": "string",
                        "description": (
                            "WeChat user id, for example "
                            "user-id@im.wechat. Obtain it from "
                            "weixin_tool-recent."
                        ),
                    },
                    "text": {
                        "type": "string",
                        "description": "Message text. Long text is split automatically.",
                    },
                },
                "required": ["to", "text"],
            },
        },
    },
    "send_media": {
        "type": "function",
        "function": {
            "name": "weixin_tool-send_media",
            "description": (
                "Send one local image, video, or file through the WeChat "
                "bridge. File fallback defaults on: voice becomes an MP3 "
                "file, and failed native image or video sends retry the "
                "unchanged source as a file. The path must be absolute and "
                "inside an approved directory."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "to": {
                        "type": "string",
                        "description": "WeChat user id from weixin_tool-recent.",
                    },
                    "media_path": {
                        "type": "string",
                        "description": "Absolute path to the local media file.",
                    },
                    "kind": {
                        "type": "string",
                        "enum": ["image", "video", "voice", "file"],
                        "description": "How WeChat should render the media.",
                    },
                    "fallback_as_file": {
                        "type": "boolean",
                        "default": True,
                        "description": (
                            "Enable default file fallback for all kinds. "
                            "Voice is converted to MP3; image and video keep "
                            "their source bytes when fallback is needed."
                        ),
                    },
                },
                "required": ["to", "media_path", "kind"],
            },
        },
    },
    "recent": {
        "type": "function",
        "function": {
            "name": "weixin_tool-recent",
            "description": (
                "List recent inbound WeChat messages known to the local weixin "
                "bridge, including the user id needed to reply."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "description": "How many recent messages to return, 1 to 50.",
                        "minimum": 1,
                        "maximum": MAX_RECENT_LIMIT,
                        "default": 10,
                    },
                },
                "required": [],
            },
        },
    },
    "status": {
        "type": "function",
        "function": {
            "name": "weixin_tool-status",
            "description": (
                "Report whether the local weixin bridge is running and logged "
                "in, and the last error it recorded."
            ),
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
            },
        },
    },
}

FLAG_TOOL_ENABLED = False
