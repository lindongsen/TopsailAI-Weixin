'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-12-01
Purpose: Unit tests for the general-purpose weixin send command line script.

The script is a thin client over the bridge socket, so the properties worth
asserting are the ones that decide whether a message is delivered or silently
lost:

1. The right bridge action is chosen. `--to` must use `send`, because only that
   action names a recipient; no `--to` must use `reply_now`, because that is the
   only action WeChat allows without a fresh inbound message.
2. A refusal never looks like a delivery. The bridge reports `ok: true` with
   `sent: false` when nothing is waiting, so the exit code must distinguish that
   from a real send.
3. Text is taken from exactly one source, and an over-long message is refused
   before it reaches the bridge, which would reject it with a protocol error.

A fake bridge replaces the socket, so these tests need no listener and no
WeChat account.
'''

import importlib.util
import os
import sys
from types import SimpleNamespace

import pytest

PROJECT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
SCRIPT_PATH = os.path.join(PROJECT_DIR, "workspace", "cli", "weixin_send.py")
# The sender script is workspace runtime data, not repository source: this
# repository's .gitignore excludes workspace/ on purpose, so a fresh clone has
# no script to import. Importing it unconditionally aborts the whole unit suite
# at collection time with a FileNotFoundError. Skip this module with a clear
# reason instead; where the runtime layout does provide the script at the
# expected path, these tests run unchanged.
if not os.path.isfile(SCRIPT_PATH):
    pytest.skip(
        "weixin_send.py is not present at {}; it is workspace runtime data "
        "outside this repository, so the send-CLI tests cannot run here".format(
            SCRIPT_PATH
        ),
        allow_module_level=True,
    )


def load_sender():
    """Import the sender script from its path, since it is not a package module.

    Returns:
        module: The imported `weixin_send` module.
    """
    spec = importlib.util.spec_from_file_location("weixin_send_under_test", SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sender = load_sender()


class FakeBridge:
    """Stand-in for the shared bridge client that records the request."""

    def __init__(self, reply):
        """Store the reply this fake returns and start with no recorded request.

        Args:
            reply (dict): The reply body to return from `call_bridge`.
        """
        self.reply = reply
        self.requests = []

    def load_config(self):
        """Return a placeholder config object.

        Returns:
            SimpleNamespace: A config with a socket path and a timeout.
        """
        return SimpleNamespace(socket_path="/tmp/fake.sock", timeout_s=1.0)

    def call_bridge(self, payload, config):
        """Record the request and return the canned reply.

        Args:
            payload (dict): The request body.
            config (SimpleNamespace): The unused config.

        Returns:
            dict: The canned reply.
        """
        self.requests.append(payload)
        return self.reply

    def describe_failure(self, error, config):
        """Return a stable failure string for the error path.

        Args:
            error (Exception): The raised error.
            config (SimpleNamespace): The unused config.

        Returns:
            str: A single-line description.
        """
        return "error: fake failure"


def send_args(text=None, to=None, file=None, json_output=False):
    """Build the argument namespace `command_send` expects.

    Args:
        text (list[str] | None): Positional text words.
        to (str | None): The `--to` value.
        file (str | None): The `--file` value.
        json_output (bool): Whether `--json` was given.

    Returns:
        SimpleNamespace: The parsed-argument stand-in.
    """
    return SimpleNamespace(text=text or [], to=to, file=file, json=json_output)


def test_send_without_recipient_uses_reply_now():
    """A message with no `--to` must address the waiting conversation."""
    bridge = FakeBridge({"ok": True, "sent": True, "to": "waiting@im.wechat"})

    code = sender.command_send(bridge, send_args(text=["hello"]))

    assert code == sender.EXIT_OK
    assert bridge.requests == [{"action": "reply_now", "text": "hello"}]


def test_send_with_recipient_uses_send_action():
    """A message with `--to` must name that recipient through the send action."""
    bridge = FakeBridge({"ok": True})

    code = sender.command_send(bridge, send_args(text=["hello"], to="user@im.wechat"))

    assert code == sender.EXIT_OK
    assert bridge.requests == [
        {"action": "send", "to": "user@im.wechat", "text": "hello"}
    ]


def test_not_sent_is_not_success():
    """`ok: true` with `sent: false` must exit non-zero, not report a delivery."""
    bridge = FakeBridge({"ok": True, "sent": False, "reason": "no pending weixin reply"})

    code = sender.command_send(bridge, send_args(text=["hello"]))

    assert code == sender.EXIT_NOT_SENT


def test_bridge_refusal_exits_failed():
    """A refused send must exit with the failure code."""
    bridge = FakeBridge({"ok": False, "error": "no conversation with user@im.wechat"})

    code = sender.command_send(bridge, send_args(text=["hello"], to="user@im.wechat"))

    assert code == sender.EXIT_SEND_FAILED


def test_empty_text_is_refused_before_the_bridge():
    """An empty message must not reach the bridge at all."""
    bridge = FakeBridge({"ok": True})

    code = sender.command_send(bridge, send_args(text=["   "]))

    assert code == sender.EXIT_USAGE
    assert bridge.requests == []


def test_over_long_text_is_refused_before_the_bridge():
    """Text above the bridge limit must be refused locally, not by the bridge."""
    bridge = FakeBridge({"ok": True})

    code = sender.command_send(bridge, send_args(text=["a" * (sender.MAX_TEXT_CHARS + 1)]))

    assert code == sender.EXIT_USAGE
    assert bridge.requests == []


def test_text_and_file_together_is_refused(tmp_path):
    """Two text sources at once must be a usage error, not a silent choice."""
    message_file = tmp_path / "message.txt"
    message_file.write_text("from file", encoding="utf-8")
    bridge = FakeBridge({"ok": True})

    with pytest.raises(SystemExit) as raised:
        sender.command_send(
            bridge, send_args(text=["from args"], file=str(message_file))
        )

    assert raised.value.code == sender.EXIT_USAGE
    assert bridge.requests == []


def test_text_is_read_from_file(tmp_path):
    """`--file` must supply the message body, with the trailing newline dropped."""
    message_file = tmp_path / "message.txt"
    message_file.write_text("line one\nline two\n", encoding="utf-8")
    bridge = FakeBridge({"ok": True, "sent": True, "to": "waiting@im.wechat"})

    code = sender.command_send(bridge, send_args(file=str(message_file)))

    assert code == sender.EXIT_OK
    assert bridge.requests == [{"action": "reply_now", "text": "line one\nline two"}]


def test_text_is_read_from_stdin(monkeypatch):
    """Piped input must supply the message body when no argument is given."""
    import io

    fake_stdin = io.StringIO("piped message\n")
    fake_stdin.isatty = lambda: False
    monkeypatch.setattr(sys, "stdin", fake_stdin)
    bridge = FakeBridge({"ok": True, "sent": True, "to": "waiting@im.wechat"})

    code = sender.command_send(bridge, send_args())

    assert code == sender.EXIT_OK
    assert bridge.requests == [{"action": "reply_now", "text": "piped message"}]


def test_empty_recipient_is_refused():
    """An explicitly empty `--to` must be a usage error, not a silent broadcast."""
    bridge = FakeBridge({"ok": True})

    code = sender.command_send(bridge, send_args(text=["hello"], to="   "))

    assert code == sender.EXIT_USAGE
    assert bridge.requests == []


def test_recent_limit_out_of_range_is_refused(monkeypatch):
    """`recent` must reject a limit the bridge would reject, before any call."""
    monkeypatch.setattr(sys, "argv", ["weixin_send.py", "recent", "--limit", "99"])

    code = sender.main()

    assert code == sender.EXIT_USAGE
