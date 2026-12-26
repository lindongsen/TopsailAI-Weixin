'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-12-26
Purpose: Step definitions for the outbound half of the web page.

The scenario drives the real bridge socket and the real HTTP boundary: the
listener sends through the bridge's own reply action, and the page reads the
merged message list the way the browser does. The step wording is distinct from
the other feature files so the two suites cannot shadow each other.
'''

import asyncio
import json
import threading
import urllib.request

import pytest
from pytest_bdd import given, parsers, scenarios, then, when

import web_config
import web_server
from harness import HUMAN, text_message

scenarios("outbound_mirror.feature")


class MirrorChannel:
    """A running web channel bound to the harness bridge socket."""

    def __init__(self, harness) -> None:
        """Start the channel on an ephemeral loopback port.

        Args:
            harness (Harness): The running listener harness.
        """
        self.config = web_config.WebConfig(
            host="127.0.0.1",
            port=0,
            max_messages=web_config.DEFAULT_MAX_MESSAGES,
            bridge_socket=harness.config.socket_path,
            bridge_timeout_s=5.0,
            operator_user=HUMAN,
            allowed_hosts=web_config.DEFAULT_ALLOWED_HOSTS,
        )
        self.server = web_server.build_server(self.config)
        self.port = self.server.server_address[1]
        self._thread = threading.Thread(
            target=self.server.serve_forever, daemon=True
        )
        self._thread.start()

    def close(self) -> None:
        """Stop the HTTP server."""
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=5)

    def get(self, path: str):
        """Perform one GET request.

        Args:
            path (str): The request path.

        Returns:
            tuple: The status code and the decoded body.
        """
        url = f"http://127.0.0.1:{self.port}{path}"
        with urllib.request.urlopen(url, timeout=5) as response:
            return response.status, response.read().decode("utf-8")

    def post(self, path: str, payload: dict):
        """Perform one POST request with the send headers.

        Args:
            path (str): The request path.
            payload (dict): The JSON body.

        Returns:
            tuple: The status code and the decoded body.
        """
        body = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", data=body, method="POST"
        )
        request.add_header("Content-Type", "application/json")
        request.add_header("X-Requested-With", "topsailai-weixin-web")
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, response.read().decode("utf-8")


def _channel(harness, context) -> MirrorChannel:
    """Return the scenario's channel, starting it on first use.

    Args:
        harness (Harness): The running listener harness.
        context (dict): The per-scenario scratch dictionary.

    Returns:
        MirrorChannel: The running channel.
    """
    channel = context.get("mirror_channel")
    if channel is None:
        channel = MirrorChannel(harness)
        context["mirror_channel"] = channel
    return channel


@pytest.fixture(autouse=True)
def _close_channel(context):
    """Stop the scenario's channel after the scenario finishes.

    Args:
        context (dict): The per-scenario scratch dictionary.

    Yields:
        None: The scenario runs between yield and teardown.
    """
    yield
    channel = context.get("mirror_channel")
    if channel is not None:
        channel.close()


@given("a bridge running with an allowlist of the operator")
def bridge_running(harness):
    """Start the bridge allowing only the operator."""
    harness.start(allowed=(HUMAN,))


@given("the operator has messaged the bot")
def operator_messaged(harness):
    """Deliver one operator message so a reply target and token exist.

    Args:
        harness (Harness): The running listener harness.
    """
    harness.send_raw(text_message("what is the status?", user=HUMAN))
    harness.wait_until(
        lambda: harness.agent.delivered, "the agent to receive the message"
    )


@given("a web channel running against the bridge socket")
def channel_running(harness, context):
    """Start the channel as the configured operator."""
    _channel(harness, context)


@when(parsers.parse('the agent sends the final answer "{text}"'))
def agent_sends_final(harness, text):
    """Call reply_pending, the action the answer hook uses.

    Args:
        harness (Harness): The running listener harness.
        text (str): The answer text.
    """
    harness.bridge({"action": "reply_pending", "text": text})


@when(parsers.parse('the operator types "{text}" on the page'))
def operator_types(harness, context, text):
    """Send one message through the page's send endpoint.

    Args:
        harness (Harness): The running listener harness.
        context (dict): The per-scenario scratch dictionary.
        text (str): The message text.
    """
    channel = _channel(harness, context)
    status, body = harness.run(
        asyncio.to_thread(lambda: channel.post("/api/send", {"text": text}))
    )
    context["send_status"] = status
    context["send_body"] = json.loads(body)


@when("the page reads the recent messages")
def page_reads(harness, context):
    """Read the message list the page would render.

    Args:
        harness (Harness): The running listener harness.
        context (dict): The per-scenario scratch dictionary.
    """
    channel = _channel(harness, context)
    status, body = harness.run(
        asyncio.to_thread(lambda: channel.get("/api/messages"))
    )
    context["messages_status"] = status
    context["messages_body"] = json.loads(body)


@then(parsers.parse('the page shows "{text}" as a sent message'))
def page_shows_sent(harness, context, text):
    """Assert the message list carries the text, labelled as sent.

    Args:
        harness (Harness): The running listener harness.
        context (dict): The per-scenario scratch dictionary.
        text (str): The expected message text.
    """
    harness.wait_until(
        lambda: any(
            message.get("text") == text and message.get("direction") == "out"
            for message in context["messages_body"].get("messages", [])
        ),
        f"the page showing {text!r} as a sent message",
    )


@then("the page shows no user id")
def page_shows_no_user_id(context):
    """Assert the page's message list discloses no user id.

    Args:
        context (dict): The per-scenario scratch dictionary.
    """
    for message in context["messages_body"].get("messages", []):
        assert "user_id" not in message, f"user_id leaked: {message}"
