#!/usr/bin/env python3
"""Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-12-01
Purpose: General-purpose command line sender for the local weixin bridge.

Why this exists: the project could already send a WeChat message, but only from
inside an agent turn. `plugin_weixin/weixin_tool.py` exposes `send` as a plugin
tool, so it is reachable only by the model; `plugin_weixin/weixin_chat.py` can
address only the waiting conversation; the two hook scripts fire on agent
events; and `workspace/cli/cluster_state_notifier.py` hard-wires its send path to
a `running -> waiting_input` transition. An operator with a shell had no way to
send arbitrary text.

This script is that missing entry point. It is deliberately thin: it does not
talk to WeChat and it does not own the bot token. It speaks the same JSON line
protocol to the same Unix socket as every other sender, and it reuses
`plugin_weixin/weixin_bridge.py` for socket resolution, timeout handling and
failure wording, so there is exactly one implementation of that logic in the
project.

Two delivery modes, because WeChat allows two different things:

- `--to <user id>` sends to one named user through the bridge `send` action.
  WeChat routes a reply with a per-conversation context token that only an
  inbound message provides, so the user must have messaged the bot recently.
- no `--to` sends to the conversation that is currently waiting, through the
  bridge `reply_now` action. This cannot reach anyone else, which is why it is
  the default. The bridge prefixes that text with a reply marker so the operator
  can tell it apart from a final answer.

Usage:

    python3 weixin_send.py status
    python3 weixin_send.py recent --limit 5
    python3 weixin_send.py send "build finished"
    python3 weixin_send.py send --to o9cq...@im.wechat "build finished"
    echo "multi line" | python3 weixin_send.py send
    python3 weixin_send.py send --file /path/to/report.txt

Exit codes:

    0  the message was accepted by the bridge
    1  the bridge refused the send, or the call failed
    2  a usage or configuration problem, nothing was sent
    3  nothing was sent because no conversation is waiting
"""

import argparse
import json
import os
import sys

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(SCRIPT_DIR)
TOOLS_DIR = os.path.join(PROJECT_DIR, "plugin_weixin")

# The bridge refuses text above this limit rather than truncating it, so the
# check happens here first and the operator gets a usable message instead of a
# protocol error.
MAX_TEXT_CHARS = 8000

EXIT_OK = 0
EXIT_SEND_FAILED = 1
EXIT_USAGE = 2
EXIT_NOT_SENT = 3


def load_bridge_module():
    """Import the project's shared bridge client.

    The socket path resolution, the timeout handling and the failure wording
    already exist in `plugin_weixin/weixin_bridge.py`, which both tool modules use. This
    script is a third consumer of the same client rather than a second copy of
    it, so a change to the protocol is made in one place.

    Returns:
        module: The imported `weixin_bridge` module.

    Raises:
        SystemExit: When the module cannot be found, so the operator sees the
            exact path that was expected instead of an ImportError traceback.
    """
    module_path = os.path.join(TOOLS_DIR, "weixin_bridge.py")
    if not os.path.isfile(module_path):
        sys.stderr.write(
            "config error: shared bridge client not found at {}\n"
            "this script must stay inside the project tree, at "
            "<project>/scripts/\n".format(module_path)
        )
        raise SystemExit(EXIT_USAGE)

    # The shared client falls back to `~/.topsailai-weixin`, which is not where
    # the installed service keeps its state. The installer links the gateway
    # state directory at `{TOPSAILAI_HOME}/gateway/topsailai-weixin/workspace/
    # .state`, so derive that path when the caller exported nothing. An explicit
    # environment value still wins, because it is only filled in when unset.
    if not os.environ.get("TOPSAILAI_WEIXIN_STATE_DIR"):
        os.environ["TOPSAILAI_WEIXIN_STATE_DIR"] = default_state_dir()

    if TOOLS_DIR not in sys.path:
        sys.path.insert(0, TOOLS_DIR)
    import weixin_bridge

    return weixin_bridge


def default_state_dir():
    """Return the gateway state directory the installed service uses.

    The installer puts the live state at
    `{TOPSAILAI_HOME}/gateway/topsailai-weixin/workspace/.state`. The home is
    `TOPSAILAI_HOME` when set, then `~/.topsailai`, then `/topsailai`, matching
    the installer. The path is resolved through the gateway's `workspace` link
    so a linked workspace keeps one real directory.

    Returns:
        str: Absolute path of the default state directory.
    """
    home = os.environ.get("TOPSAILAI_HOME") or os.path.join(
        os.path.expanduser("~"), ".topsailai"
    )
    if not os.path.isdir(home):
        home = "/topsailai"
    gateway = os.path.join(os.path.realpath(home), "gateway", "topsailai-weixin")
    return os.path.join(gateway, "workspace", ".state")


def read_text(args):
    """Return the message text from the argument, a file, or standard input.

    Args:
        args (argparse.Namespace): Parsed arguments carrying `text` and `file`.

    Returns:
        str: The message text, stripped of trailing newlines.

    Raises:
        SystemExit: When no text source was given, or two were given at once.
    """
    if args.text and args.file:
        sys.stderr.write("usage error: give text arguments or --file, not both\n")
        raise SystemExit(EXIT_USAGE)

    if args.file:
        try:
            with open(args.file, "r", encoding="utf-8") as handle:
                return handle.read().rstrip("\n")
        except OSError as error:
            sys.stderr.write(
                "usage error: cannot read {}: {}: {}\n".format(
                    args.file, type(error).__name__, error
                )
            )
            raise SystemExit(EXIT_USAGE)

    if args.text:
        return " ".join(args.text)

    if sys.stdin.isatty():
        sys.stderr.write(
            "usage error: no text given; pass it as arguments, with --file, "
            "or pipe it on standard input\n"
        )
        raise SystemExit(EXIT_USAGE)

    return sys.stdin.read().rstrip("\n")


def emit(payload, as_json, human_line):
    """Print one result either as JSON or as a single human readable line.

    Args:
        payload (dict): The machine readable result.
        as_json (bool): When True, print the JSON document instead.
        human_line (str): The line printed when JSON was not requested.
    """
    if as_json:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    else:
        sys.stdout.write(human_line + "\n")
    sys.stdout.flush()


def command_status(bridge, args):
    """Report whether the bridge is running and logged in.

    Args:
        bridge (module): The shared bridge client.
        args (argparse.Namespace): Parsed arguments.

    Returns:
        int: The process exit code.
    """
    config = bridge.load_config()
    try:
        reply = bridge.call_bridge({"action": "status"}, config)
    except Exception as error:
        sys.stderr.write(bridge.describe_failure(error, config) + "\n")
        return EXIT_SEND_FAILED

    if not reply.get("ok"):
        sys.stderr.write(
            "error: {}\n".format(reply.get("error") or "unknown bridge error")
        )
        return EXIT_SEND_FAILED

    summary = {
        "running": True,
        "logged_in": bool(reply.get("logged_in")),
        "account_id": reply.get("account_id") or "",
        "last_error": reply.get("last_error") or "",
    }
    human = "bridge running, logged_in={}, account={}".format(
        summary["logged_in"], summary["account_id"] or "(unknown)"
    )
    if summary["last_error"]:
        human += ", last_error={}".format(summary["last_error"])
    emit(summary, args.json, human)
    return EXIT_OK


def command_recent(bridge, args):
    """List recent inbound messages, including the user ids a send needs.

    Args:
        bridge (module): The shared bridge client.
        args (argparse.Namespace): Parsed arguments carrying `limit`.

    Returns:
        int: The process exit code.
    """
    config = bridge.load_config()
    try:
        reply = bridge.call_bridge({"action": "recent", "limit": args.limit}, config)
    except Exception as error:
        sys.stderr.write(bridge.describe_failure(error, config) + "\n")
        return EXIT_SEND_FAILED

    if not reply.get("ok"):
        sys.stderr.write(
            "error: {}\n".format(reply.get("error") or "unknown bridge error")
        )
        return EXIT_SEND_FAILED

    messages = reply.get("messages") or []
    if args.json:
        emit({"messages": messages}, True, "")
        return EXIT_OK

    if not messages:
        sys.stdout.write("no recent inbound messages\n")
        sys.stdout.flush()
        return EXIT_OK

    for message in messages:
        sys.stdout.write(
            "{}  {}  {}\n".format(
                message.get("timestamp_ms", ""),
                message.get("user_id", ""),
                (message.get("text") or "").replace("\n", " ")[:120],
            )
        )
    sys.stdout.flush()
    return EXIT_OK


def command_send(bridge, args):
    """Send one message, to a named user or to the waiting conversation.

    Args:
        bridge (module): The shared bridge client.
        args (argparse.Namespace): Parsed arguments carrying `to`, `text`, `file`.

    Returns:
        int: The process exit code.
    """
    text = read_text(args)
    if not text.strip():
        sys.stderr.write("usage error: the message text is empty\n")
        return EXIT_USAGE
    if len(text) > MAX_TEXT_CHARS:
        sys.stderr.write(
            "usage error: text is {} characters, the bridge limit is {}; "
            "split it into several messages\n".format(len(text), MAX_TEXT_CHARS)
        )
        return EXIT_USAGE

    recipient = (args.to or "").strip()
    if args.to is not None and not recipient:
        sys.stderr.write("usage error: --to must be a non-empty WeChat user id\n")
        return EXIT_USAGE

    if recipient:
        payload = {"action": "send", "to": recipient, "text": text}
        target = recipient
    else:
        payload = {"action": "reply_now", "text": text}
        target = "waiting conversation"

    config = bridge.load_config()
    try:
        reply = bridge.call_bridge(payload, config)
    except Exception as error:
        sys.stderr.write(bridge.describe_failure(error, config) + "\n")
        return EXIT_SEND_FAILED

    if not reply.get("ok"):
        reason = reply.get("error") or "unknown bridge error"
        sys.stderr.write("error: {}\n".format(reason))
        if "prepare failed" in reason:
            sys.stderr.write(
                "note: 'prepare failed' is transient and correlates with inbound "
                "recency; re-run the command\n"
            )
        return EXIT_SEND_FAILED

    # The pending-conversation actions report success with `sent: false` when
    # nothing is waiting. That is not an error, but it is also not a delivery,
    # so it must not exit 0.
    if not recipient and not reply.get("sent"):
        reason = reply.get("reason") or "no waiting conversation"
        emit(
            {"sent": False, "reason": reason},
            args.json,
            "not sent: {}".format(reason),
        )
        return EXIT_NOT_SENT

    delivered_to = reply.get("to") or recipient
    emit(
        {"sent": True, "to": delivered_to, "chars": len(text)},
        args.json,
        "sent {} characters to {}".format(len(text), delivered_to),
    )
    return EXIT_OK


def build_parser():
    """Build the argument parser with its three subcommands.

    Returns:
        argparse.ArgumentParser: The configured parser.
    """
    parser = argparse.ArgumentParser(
        description="Send a WeChat message through the local weixin bridge.",
        epilog=(
            "Without --to the message goes to the conversation that is waiting, "
            "which is the only recipient WeChat allows without a fresh inbound "
            "message."
        ),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    send_parser = subparsers.add_parser(
        "send", help="send one message"
    )
    send_parser.add_argument(
        "text",
        nargs="*",
        help="message text; omit it to read standard input",
    )
    send_parser.add_argument(
        "--to",
        default=None,
        help="WeChat user id; omit to send to the waiting conversation",
    )
    send_parser.add_argument(
        "--file",
        default=None,
        help="read the message text from this file instead of the arguments",
    )
    send_parser.add_argument(
        "--json", action="store_true", help="print the result as JSON"
    )
    send_parser.set_defaults(handler=command_send)

    status_parser = subparsers.add_parser(
        "status", help="report whether the bridge is running and logged in"
    )
    status_parser.add_argument(
        "--json", action="store_true", help="print the result as JSON"
    )
    status_parser.set_defaults(handler=command_status)

    recent_parser = subparsers.add_parser(
        "recent", help="list recent inbound messages and their user ids"
    )
    recent_parser.add_argument(
        "--limit",
        type=int,
        default=10,
        help="how many messages to list, 1 to 50 (default 10)",
    )
    recent_parser.add_argument(
        "--json", action="store_true", help="print the result as JSON"
    )
    recent_parser.set_defaults(handler=command_recent)

    return parser


def main():
    """Entry point: parse the command and dispatch it.

    Returns:
        int: The process exit code.
    """
    parser = build_parser()
    args = parser.parse_args()

    if args.command == "recent" and not 1 <= args.limit <= 50:
        sys.stderr.write("usage error: --limit must be between 1 and 50\n")
        return EXIT_USAGE

    bridge = load_bridge_module()
    return args.handler(bridge, args)


if __name__ == "__main__":
    sys.exit(main())
