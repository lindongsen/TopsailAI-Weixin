#!/usr/bin/env python3
"""Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-12-03
Purpose: Feed a synthetic inbound message into the weixin listener.

Why this exists: the listener already accepts messages from WeChat and hands
them to the agent, but nothing local could reach that intake. Every existing
sender pushes text *out* to WeChat; none pushes text *in*. A scheduled task that
finds a broken pipeline therefore had no way to reach the agent the way the
operator does.

This script is that missing entry point. It speaks the same JSON line protocol
to the same Unix socket as every other bridge client, and it reuses
`plugin_weixin/weixin_bridge.py` for socket resolution, timeout handling and failure
wording, so there is exactly one implementation of that logic in the project.

The message is not queued here. The listener hands it to its own inbound intake,
so it passes the same allowlist, command dispatch, short-message guard and
queue-full check as a message the operator typed. That is the whole point: this
is the receive path, not a second, weaker path beside it.

One limit is worth stating plainly. A synthetic message carries no WeChat
context token of its own, so it cannot create a new conversation. The agent's
answer reaches WeChat only when the operator has messaged the bot recently
enough that a token is still cached. Injection is for waking the agent, not for
guaranteeing a reply.

Usage:

    python3 weixin_inject.py --user-id o9cq...@im.wechat "pipeline 123 failed"
    echo "multi line" | python3 weixin_inject.py --user-id o9cq...@im.wechat
    python3 weixin_inject.py --user-id o9cq...@im.wechat --file /path/report.txt

Exit codes:

    0  the listener accepted the message into its inbound intake
    1  the listener refused it, or the call failed
    2  a usage or configuration problem, nothing was injected
"""

import argparse
import json
import os
import sys

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(SCRIPT_DIR)
TOOLS_DIR = os.path.join(PROJECT_DIR, "plugin_weixin")

# The bridge refuses text above this limit rather than truncating it, so the
# check happens here first and the caller gets a usable message instead of a
# protocol error.
MAX_TEXT_CHARS = 8000

EXIT_OK = 0
EXIT_INJECT_FAILED = 1
EXIT_USAGE = 2


def load_bridge_module():
    """Import the project's shared bridge client.

    The socket path resolution, the timeout handling and the failure wording
    already exist in `plugin_weixin/weixin_bridge.py`, which both tool modules and
    `weixin_send.py` use. This script is a fourth consumer of the same client
    rather than a second copy of it, so a change to the protocol is made in one
    place.

    Returns:
        module: The imported `weixin_bridge` module.

    Raises:
        SystemExit: When the module cannot be found, so the caller sees the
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


def command_inject(bridge, args):
    """Inject one synthetic inbound message into the listener.

    Args:
        bridge (module): The shared bridge client.
        args (argparse.Namespace): Parsed arguments carrying `user_id`, `kind`,
            `text` and `file`.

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

    user_id = (args.user_id or "").strip()
    if not user_id:
        sys.stderr.write("usage error: --user-id must be a non-empty WeChat user id\n")
        return EXIT_USAGE

    kind = (args.kind or "text").strip()
    if not kind:
        sys.stderr.write("usage error: --kind must be a non-empty string\n")
        return EXIT_USAGE

    payload = {
        "action": "inject_inbound",
        "user_id": user_id,
        "text": text,
        "kind": kind,
    }

    config = bridge.load_config()
    try:
        reply = bridge.call_bridge(payload, config)
    except Exception as error:
        sys.stderr.write(bridge.describe_failure(error, config) + "\n")
        return EXIT_INJECT_FAILED

    if not reply.get("ok"):
        sys.stderr.write(
            "error: {}\n".format(reply.get("error") or "unknown bridge error")
        )
        return EXIT_INJECT_FAILED

    emit(
        {"injected": True, "user_id": reply.get("user_id") or user_id, "chars": len(text)},
        args.json,
        "injected {} characters as {}".format(len(text), reply.get("user_id") or user_id),
    )
    return EXIT_OK


def build_parser():
    """Build the argument parser.

    Returns:
        argparse.ArgumentParser: The configured parser.
    """
    parser = argparse.ArgumentParser(
        description=(
            "Feed a synthetic inbound message into the weixin listener, so the "
            "agent receives it the way it receives a message the operator typed."
        ),
        epilog=(
            "The listener applies its normal allowlist, command dispatch and "
            "short-message guard to the injected text. A synthetic message "
            "carries no WeChat context token, so it cannot start a new "
            "conversation; the answer reaches WeChat only while a token from a "
            "recent real message is still cached."
        ),
    )
    parser.add_argument(
        "text",
        nargs="*",
        help="message text; omit it to read standard input",
    )
    parser.add_argument(
        "--user-id",
        required=True,
        help="WeChat user id the message is attributed to",
    )
    parser.add_argument(
        "--kind",
        default="text",
        help="message kind, for example text (default text)",
    )
    parser.add_argument(
        "--file",
        default=None,
        help="read the message text from this file instead of the arguments",
    )
    parser.add_argument(
        "--json", action="store_true", help="print the result as JSON"
    )
    parser.set_defaults(handler=command_inject)
    return parser


def main():
    """Entry point: parse the arguments and inject the message.

    Returns:
        int: The process exit code.
    """
    parser = build_parser()
    args = parser.parse_args()

    bridge = load_bridge_module()
    return args.handler(bridge, args)


if __name__ == "__main__":
    sys.exit(main())
