'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-12-26
Purpose: Talk to the local weixin bridge socket from the web channel.

The web channel is a bridge client, not a second listener: it never owns the
bot token, never polls WeChat, and never reads the listener's state files. It
speaks the same JSON-line protocol as every other client, and it reuses
`plugin_weixin/weixin_bridge.py` for the socket call and the failure wording, so
there is exactly one implementation of that logic in the project.

Only four existing actions are used: `recent`, `status`, `send` and
`inject_inbound`. No action is added for this channel, because the dispatch
table is pinned by the skill document guard and the skill belongs to another
ledger.
'''

import os
import sys

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS_DIR = os.path.join(PROJECT_DIR, "plugin_weixin")

if TOOLS_DIR not in sys.path:
    sys.path.insert(0, TOOLS_DIR)

import weixin_bridge  # noqa: E402  (path is prepared above)

# The bridge refuses text above this limit rather than truncating it, so the
# channel checks it first and the operator gets a usable message.
MAX_TEXT_CHARS = 8000
# The bridge refuses a `recent` limit above this value.
MAX_RECENT_LIMIT = 50


class BridgeError(Exception):
    """Raised when the bridge cannot be reached or refuses a request."""


def _bridge_config(config):
    """Build the shared client's config from the web channel config.

    Args:
        config (web_config.WebConfig): Resolved web channel configuration.

    Returns:
        weixin_bridge.BridgeConfig: The socket location and timeout.
    """
    return weixin_bridge.BridgeConfig(
        socket_path=config.bridge_socket,
        timeout_s=config.bridge_timeout_s,
    )


def _call(config, payload):
    """Send one request to the bridge and return its reply.

    Args:
        config (web_config.WebConfig): Resolved web channel configuration.
        payload (dict): The request body, including an `action` key.

    Returns:
        dict: The decoded bridge reply.

    Raises:
        BridgeError: When the bridge is unreachable or the reply is unusable.
    """
    bridge_config = _bridge_config(config)
    try:
        reply = weixin_bridge.call_bridge(payload, bridge_config)
    except Exception as error:
        raise BridgeError(
            weixin_bridge.describe_failure(error, bridge_config)
        ) from error
    if not isinstance(reply, dict):
        raise BridgeError("error: bridge returned an unexpected reply")
    return reply


def status(config):
    """Read the bridge login state.

    Args:
        config (web_config.WebConfig): Resolved web channel configuration.

    Returns:
        dict: The bridge reply.

    Raises:
        BridgeError: When the bridge is unreachable.
    """
    return _call(config, {"action": "status"})


def recent(config, limit, include_outbound=True):
    """Read the newest messages the bridge has observed.

    The web channel mirrors the whole conversation, so it asks for both
    directions: the messages received from WeChat and the ones sent to it. The
    bridge labels each message with its direction when the outbound half is
    requested.

    Args:
        config (web_config.WebConfig): Resolved web channel configuration.
        limit (int): How many messages to ask for, 1 to 50.
        include_outbound (bool): Whether to merge the outbound messages in.

    Returns:
        list[dict]: The messages, oldest first.

    Raises:
        BridgeError: When the bridge is unreachable or refuses the request.
    """
    bounded = max(1, min(int(limit), MAX_RECENT_LIMIT))
    reply = _call(
        config,
        {
            "action": "recent",
            "limit": bounded,
            "include_outbound": bool(include_outbound),
        },
    )
    if not reply.get("ok"):
        raise BridgeError(
            "error: " + (reply.get("error") or "unknown bridge error")
        )
    messages = reply.get("messages")
    if not isinstance(messages, list):
        return []
    return [message for message in messages if isinstance(message, dict)]


def inject_inbound(config, user_id, text, kind="text"):
    """Feed one message through the listener's own inbound intake.

    Args:
        config (web_config.WebConfig): Resolved web channel configuration.
        user_id (str): The WeChat user id the message is attributed to.
        text (str): The message text.
        kind (str): The message kind, normally `text`.

    Returns:
        dict: The bridge reply.

    Raises:
        BridgeError: When the bridge is unreachable.
    """
    return _call(
        config,
        {
            "action": "inject_inbound",
            "user_id": user_id,
            "text": text,
            "kind": kind,
        },
    )


def send(config, user_id, text):
    """Send one text message to the configured WeChat conversation.

    Args:
        config (web_config.WebConfig): Resolved web channel configuration.
        user_id (str): The WeChat user id to address.
        text (str): The message text.

    Returns:
        dict: The bridge reply.

    Raises:
        BridgeError: When the bridge is unreachable.
    """
    return _call(config, {"action": "send", "to": user_id, "text": text})
