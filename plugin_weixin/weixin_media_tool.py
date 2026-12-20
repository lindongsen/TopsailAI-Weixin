'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-12-21
Purpose: Outbound media tool for the TopsailAI agent.

The bridge already sends images, videos, voice messages, and files, but the
only registered tool was the text reply. This module exposes the media send as
one action so a session can deliver a local file to the conversation it is
answering.

It is a separate module from weixin_tool.py on purpose. The plugin loader
decides enablement per module, so enabling weixin_tool.py would also register
weixin_tool-send, weixin_tool-recent and weixin_tool-status, which let the agent
read and answer other people's conversations. This module exposes one action
and no recipient parameter: it addresses the conversation that is already
waiting, or the configured operator when the turn was started from another
channel, so it cannot contact anyone else.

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

MEDIA_KINDS = ("image", "video", "voice", "file")


def send_media(
    media_path: str, kind: str, fallback_as_file: bool = True
) -> str:
    """Send one local image, video, voice message, or file through WeChat.

    Use this to deliver a file the task produced, such as a screenshot, a
    rendered video, or a report. The source must be an absolute path inside a
    directory approved by the listener. File fallback defaults on: voice is
    converted to MP3 and sent as a file, while image and video retry their
    unchanged source as a file after an observable native-send failure.

    Only the conversation that is currently waiting can be reached, or the
    configured operator when this turn was started from a channel that never
    reached WeChat. There is no recipient parameter, because WeChat requires a
    per-conversation context token supplied by an inbound message, and the agent
    must not be able to message anyone else.

    Args:
        media_path (str): Absolute path to the local source file.
        kind (str): One of image, video, voice, or file.
        fallback_as_file (bool): Enable file fallback for every media kind.
            Defaults to true.

    Returns:
        str: "ok" when WeChat accepted the message, "not sent: <reason>" when
            no conversation is waiting and no operator is configured, otherwise
            "error: <reason>".
    """
    if not isinstance(media_path, str) or not media_path.strip():
        return "error: parameter 'media_path' must be a non-empty absolute path"
    if not isinstance(kind, str) or kind not in MEDIA_KINDS:
        return "error: parameter 'kind' must be image, video, voice, or file"
    if not isinstance(fallback_as_file, bool):
        return "error: parameter 'fallback_as_file' must be a boolean"

    config = weixin_bridge.load_config()
    try:
        reply_body = weixin_bridge.send_media_now(
            media_path.strip(),
            kind,
            config,
            fallback_as_file=fallback_as_file,
        )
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
    send_media=send_media,
)

TOOLS_INFO = {
    "send_media": {
        "type": "function",
        "function": {
            "name": "weixin_media_tool-send_media",
            "description": (
                "Send one local image, video, voice message, or file to the "
                "waiting WeChat conversation right now, without ending the "
                "current turn. Use it when the operator should see a file the "
                "task produced. The path must be absolute and inside an "
                "approved directory. File fallback defaults on: voice becomes "
                "an MP3 file, and failed native image or video sends retry the "
                "unchanged source as a file. It reaches the conversation that "
                "is currently waiting, or the configured operator when the "
                "turn was started from another channel such as a cluster "
                "delivery or a scheduler task."
            ),
            "parameters": {
                "type": "object",
                "properties": {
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
                "required": ["media_path", "kind"],
            },
        },
    },
}

# Enabled by default so the operator only has to point TOPSAILAI_PLUGIN_TOOLS at
# this folder. Requiring TOPSAILAI_ENABLED_TOOLS instead would be a trap: that
# variable is an allowlist, so setting it without a "+" entry silently disables
# every built-in tool that is not named in it.
FLAG_TOOL_ENABLED = True
