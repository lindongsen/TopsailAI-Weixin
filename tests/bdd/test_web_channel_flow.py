'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-12-26
Purpose: Step definitions for the local web channel.

The channel is driven at its real HTTP boundary against the harness's real
bridge socket, so the socket call, the framing and the HTTP reply are all
exercised rather than mocked away. The listener is the harness's own, so a
message typed on the page reaches the mocked agent through the same inbound
intake a WeChat message uses.

The HTTP request runs on the harness's event loop through `asyncio.to_thread`:
the bridge socket is served by that loop, so a blocking request from the test
thread would wait for a reply the loop can never produce.
'''

import asyncio
import json
import threading
import urllib.error
import urllib.request

import pytest
from pytest_bdd import given, parsers, scenarios, then, when

import web_config
import web_server
from harness import HUMAN, text_message

scenarios("web_channel.feature")

SEND_HEADERS = {
    "Content-Type": "application/json",
    "X-Requested-With": "topsailai-weixin-web",
}


class WebChannel:
    """A running web channel bound to the harness bridge socket."""

    def __init__(self, harness, operator: str) -> None:
        """Start the channel on an ephemeral loopback port.

        Args:
            harness (Harness): The running listener harness.
            operator (str): The operator user id the channel may address.
        """
        self.config = web_config.WebConfig(
            host="127.0.0.1",
            port=0,
            max_messages=web_config.DEFAULT_MAX_MESSAGES,
            bridge_socket=harness.config.socket_path,
            bridge_timeout_s=5.0,
            operator_user=operator,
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

    def url(self, path: str) -> str:
        """Return the absolute URL of one path.

        Args:
            path (str): The request path.

        Returns:
            str: The absolute URL.
        """
        return f"http://127.0.0.1:{self.port}{path}"

    def get(self, path: str, host: str | None = None):
        """Perform one GET request.

        Args:
            path (str): The request path.
            host (str | None): Optional Host header override.

        Returns:
            tuple: The status code and the decoded body.
        """
        request = urllib.request.Request(self.url(path))
        if host is not None:
            request.add_header("Host", host)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, response.read().decode("utf-8")
        except urllib.error.HTTPError as error:
            return error.code, error.read().decode("utf-8")

    def post(self, path: str, payload: dict):
        """Perform one POST request with the send headers.

        Args:
            path (str): The request path.
            payload (dict): The JSON body.

        Returns:
            tuple: The status code and the decoded body.
        """
        body = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(self.url(path), data=body, method="POST")
        for name, value in SEND_HEADERS.items():
            request.add_header(name, value)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, response.read().decode("utf-8")
        except urllib.error.HTTPError as error:
            return error.code, error.read().decode("utf-8")


def _channel(harness, context) -> WebChannel:
    """Return the scenario's running web channel, starting it on first use.

    Args:
        harness (Harness): The running listener harness.
        context (dict): The per-scenario scratch dictionary.

    Returns:
        WebChannel: The running channel.
    """
    channel = context.get("web_channel")
    if channel is None:
        channel = WebChannel(harness, operator=HUMAN)
        context["web_channel"] = channel
    return channel


def _request(harness, call):
    """Run one blocking HTTP call while the harness loop keeps serving.

    Args:
        harness (Harness): The running listener harness.
        call (callable): The blocking call to perform.

    Returns:
        The call's return value.
    """
    return harness.run(asyncio.to_thread(call))


@pytest.fixture(autouse=True)
def _close_web_channel(context):
    """Stop the scenario's web channel after the scenario finishes.

    Args:
        context (dict): The per-scenario scratch dictionary.

    Yields:
        None: The scenario runs between yield and teardown.
    """
    yield
    channel = context.get("web_channel")
    if channel is not None:
        channel.close()


@given("the bridge is running")
def bridge_running(harness):
    """Start the bridge with no allowlist restriction."""
    harness.start()


@given("the bridge is running with an allowlist of the operator")
def bridge_running_allowlisted(harness):
    """Start the bridge allowing only the operator."""
    harness.start(allowed=(HUMAN,))


@given("the web channel is running against the bridge socket")
def web_channel_running(harness, context):
    """Start the channel as the configured operator."""
    _channel(harness, context)


@given("the web channel is running without an operator")
def web_channel_running_without_operator(harness, context):
    """Start the channel with no operator, so it has no recipient."""
    context["web_channel"] = WebChannel(harness, operator="")


@when("the page asks for the recent messages")
def page_asks_recent(harness, context):
    """Read the message list the page would render."""
    channel = _channel(harness, context)
    status, body = _request(harness, lambda: channel.get("/api/messages"))
    context["messages_status"] = status
    context["messages_body"] = json.loads(body)


@when(parsers.parse('the operator types "{text}" on the page'))
def operator_types(harness, context, text):
    """Send one message through the page's send endpoint."""
    channel = _channel(harness, context)
    status, body = _request(
        harness, lambda: channel.post("/api/send", {"text": text})
    )
    context["send_status"] = status
    context["send_body"] = json.loads(body)


@when("a page on another origin asks for the recent messages")
def foreign_origin_asks(harness, context):
    """Ask for the message list with a Host header from another origin."""
    channel = _channel(harness, context)
    status, body = _request(
        harness, lambda: channel.get("/api/messages", host="evil.example")
    )
    context["messages_status"] = status
    context["messages_body"] = json.loads(body)


@then(parsers.parse('the page shows "{text}"'))
def page_shows(harness, context, text):
    """Assert the message list carries the text the bridge received.

    Args:
        harness (Harness): The running listener harness.
        context (dict): The per-scenario scratch dictionary.
        text (str): The expected message text.
    """
    harness.wait_until(
        lambda: any(
            message.get("text") == text
            for message in context["messages_body"].get("messages", [])
        ),
        f"the page showing {text!r}",
    )


@then("the page shows no user id")
def page_shows_no_user_id(context):
    """Assert the page's message list discloses no user id."""
    for message in context["messages_body"].get("messages", []):
        assert "user_id" not in message, f"user_id leaked: {message}"


@then("the message is sent to the operator")
def message_sent_to_operator(harness):
    """Assert the typed message was mirrored to the operator's conversation."""
    harness.wait_until(
        lambda: "hello from the web" in harness.sent_texts(),
        "the typed message to be mirrored to WeChat",
    )


@then("the web channel refuses the request")
def channel_refuses(context):
    """Assert the foreign Host header was refused."""
    assert context["messages_status"] == 403
    assert context["messages_body"].get("ok") is False


@then("the web channel refuses the send")
def channel_refuses_send(context):
    """Assert the send was refused because no operator is configured."""
    assert context["send_status"] == 400
    assert context["send_body"].get("ok") is False
    assert "operator" in context["send_body"].get("error", "")


@then("the agent receives nothing")
def agent_receives_nothing(harness):
    """Assert nothing reached the agent."""
    harness.wait_until(
        lambda: harness.fake.polls >= 1, "the bridge to poll for messages"
    )
    harness.run(asyncio.sleep(0.2))
    assert harness.agent.delivered == []


@when(parsers.parse('the operator sends the text "{text}"'))
def operator_sends_text(harness, text):
    """Deliver one plain text message from the operator.

    Args:
        harness (Harness): The running listener harness.
        text (str): The text from the scenario.
    """
    harness.send_raw(text_message(text, user=HUMAN))


@then(parsers.parse('the agent receives exactly "{text}"'))
def agent_receives_text(harness, text):
    """Assert the agent received caller-selected text unchanged.

    Args:
        harness (Harness): The running listener harness.
        text (str): The expected message.
    """
    harness.wait_until(
        lambda: harness.agent.delivered == [text],
        f"the agent receiving {text!r}",
    )


@given("the operator has just sent a message")
def operator_sent(harness):
    """Deliver one operator message so a reply target and token exist.

    The delivered list is cleared afterwards so the scenario's own assertion
    still sees only the message it typed on the page.

    Args:
        harness (Harness): The running listener harness.
    """
    harness.send_raw(text_message("what is the status?", user=HUMAN))
    harness.wait_until(
        lambda: harness.agent.delivered, "the agent to receive the message"
    )
    harness.agent.delivered.clear()
