'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-25
Purpose: Mid-turn WeChat reply tool for the TopsailAI agent.

The reply hook sends the final answer, which only exists once a turn ends. When
the operator asks something while a task is still running, the agent needs to
answer immediately and then keep working. This tool provides exactly that: it
sends one message into the conversation that is waiting, and the turn continues.

It is a separate module from weixin_tool.py on purpose. The plugin loader decides
enablement per module, so enabling weixin_tool.py would also register weixin_tool-send and
weixin_tool-recent, which let the agent read and answer other people's conversations.
This module exposes one action and no recipient parameter: it addresses the
conversation that is already waiting, or the configured operator when the turn
was started from another channel, so it cannot contact anyone else.

The fallback exists because the operator can drive the agent from a channel that
never reaches WeChat — the ai_team input path, a cluster delivery, a scheduler
task. In that case no inbound message exists, so no pending marker is ever set,
and without the fallback the reply would be refused on every such turn. The
recipient is the configured operator, never a guess, and the bridge disables the
fallback when no operator is configured.

The tool never talks to WeChat directly. It sends one JSON line to the local
bridge socket owned by the listener, which is the single owner of the bot token
and the long-poll cursor.

Nothing here performs I/O at import time. The loader imports every module in the
plugin folder before it checks whether the module is enabled, so an import-time
connection would open even when the operator never opted in.
'''

try:
    from . import weixin_bridge
except ImportError:  # Loaded as a top-level module, as the unit tests do.
    import weixin_bridge

MAX_TEXT_CHARS = 8000


def reply(text: str) -> str:
    """Send a message to the waiting WeChat conversation without ending the turn.

    Use this when the operator asks a question while a task is still running and
    the answer should not wait for the final result. The message is delivered
    immediately and the task continues afterwards. The final answer is still
    sent separately when the turn ends.

    Only the conversation that is currently waiting can be reached, or the
    configured operator when this turn was started from a channel that never
    reached WeChat. There is no recipient parameter, because WeChat requires a
    per-conversation context token supplied by an inbound message, and the agent
    must not be able to message anyone else.

    Args:
        text (str): The message text to send now. Keep it short: this is an
            interim answer, not the final report.

    Returns:
        str: "ok" when the message was accepted, "not sent: <reason>" when no
            conversation is waiting and no operator is configured, otherwise
            "error: <reason>".
    """
    if not isinstance(text, str) or not text.strip():
        return "error: parameter 'text' must be a non-empty string"
    if len(text) > MAX_TEXT_CHARS:
        return f"error: text is longer than {MAX_TEXT_CHARS} characters"

    config = weixin_bridge.load_config()
    payload = {"action": "reply_now", "text": text}

    try:
        reply_body = weixin_bridge.call_bridge(payload, config)
    except Exception as error:
        return weixin_bridge.describe_failure(error, config)

    if not reply_body.get("ok"):
        reason = reply_body.get("error") or "unknown bridge error"
        return f"error: {reason}"

    if not reply_body.get("sent"):
        reason = reply_body.get("reason") or "no waiting conversation"
        return f"not sent: {reason}"

    return "ok"


TOOLS = dict(
    reply=reply,
)

TOOLS_INFO = {
    "reply": {
        "type": "function",
        "function": {
            "name": "weixin_chat-reply",
            "description": (
                "Send a message to the waiting WeChat conversation right now, "
                "without ending the current turn. Use it when the operator asks "
                "something mid-task and the answer should not wait for the final "
                "result. The task continues afterwards and the final answer is "
                "still delivered when the turn ends. It reaches the conversation "
                "that is currently waiting, or the configured operator when the "
                "turn was started from another channel such as a cluster "
                "delivery or a scheduler task."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {
                        "type": "string",
                        "description": (
                            "Message text to send now. Keep it short: this is an "
                            "interim answer, not the final report."
                        ),
                    },
                },
                "required": ["text"],
            },
        },
    },
}

# Enabled by default so the operator only has to point TOPSAILAI_PLUGIN_TOOLS at
# this folder. Requiring TOPSAILAI_ENABLED_TOOLS instead would be a trap: that
# variable is an allowlist, so setting it without a "+" entry silently disables
# every built-in tool that is not named in it.
FLAG_TOOL_ENABLED = True
