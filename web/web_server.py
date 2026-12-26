'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-12-26
Purpose: Serve the local web channel that mirrors the WeChat conversation.

The channel is a bridge client, not a second listener. It reads the conversation
through the existing `recent` action, asking for both directions so the page
mirrors what WeChat shows: the messages received from WeChat and the ones the
bridge sent to it. It sends a message by feeding it through the listener's own
inbound intake (`inject_inbound`) and mirroring it to the configured WeChat
conversation (`send`). It never owns the bot token, never polls WeChat, and
never reads the listener's state files.

There is no user identity: no login, no account, no user id in the page or in
its API. The single recipient is the configured operator, resolved by the
server from the first entry of `TOPSAILAI_WEIXIN_ALLOWED_USERS`. An empty
allowlist leaves no operator, and the channel then refuses to send instead of
guessing a recipient.

Access control is structural rather than a login:

- the server binds loopback by default, because the channel has no
  authentication;
- a request whose Host header is not an allowed host name is refused, because a
  page on another origin could otherwise reach the loopback port through DNS
  rebinding and read the conversation;
- the send endpoint requires a JSON content type and a custom request header,
  neither of which a cross-origin page can set without a preflight the server
  never answers, so a foreign page cannot drive it;
- the request body is bounded, so one request cannot exhaust memory.
'''

import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import web_bridge  # noqa: E402  (path is prepared above)
from web_config import WebConfig, load_config  # noqa: E402
from web_page import render_page  # noqa: E402

# A message body is bounded: the bridge refuses text above 8000 characters, and
# a JSON envelope adds a little on top. The cap keeps one request from
# exhausting memory.
MAX_BODY_BYTES = 64 * 1024
# The header a same-origin page sets on send. A cross-origin page cannot set a
# custom header without a preflight, and this server answers no preflight.
SEND_HEADER = "X-Requested-With"
SEND_HEADER_VALUE = "topsailai-weixin-web"
# The fields the page is allowed to see. `user_id` is deliberately absent: the
# channel has no user concept, and the page must not disclose who is talking to
# the bot. `direction` is what tells an inbound message from one the bridge sent
# to WeChat, so the page can show both sides of the conversation.
VISIBLE_FIELDS = ("text", "kind", "timestamp_ms", "direction")


def _visible(message):
    """Reduce one bridge message to the fields the page may show.

    Args:
        message (dict): One message as the bridge reported it.

    Returns:
        dict: The visible fields only.
    """
    return {field: message.get(field) for field in VISIBLE_FIELDS}


class WebChannel:
    """The bridge-facing half of the channel, kept free of HTTP details."""

    def __init__(self, config: WebConfig) -> None:
        """Store the resolved configuration.

        Args:
            config (WebConfig): Resolved web channel configuration.
        """
        self._config = config

    def messages(self):
        """Read the newest messages in both directions and the login state.

        Returns:
            dict: `ok`, `messages`, `logged_in`, and `error` when the bridge
                could not be reached.
        """
        try:
            state = web_bridge.status(self._config)
            messages = web_bridge.recent(self._config, self._config.max_messages)
        except web_bridge.BridgeError as error:
            return {"ok": False, "error": str(error), "messages": []}
        return {
            "ok": True,
            "logged_in": bool(state.get("logged_in")),
            "messages": [_visible(message) for message in messages],
        }

    def send(self, text):
        """Feed one message to the agent and mirror it to WeChat.

        The injection runs first: a message the listener refuses must not be
        mirrored, because the operator would then see it in WeChat while the
        agent never received it. A failed mirror is reported as a partial
        result, because the agent did receive the message.

        Args:
            text (str): The message text.

        Returns:
            dict: `ok`, `mirrored`, and `mirror_error` when the mirror failed.
        """
        if not isinstance(text, str) or not text.strip():
            return {"ok": False, "error": "message text must not be empty"}
        if len(text) > web_bridge.MAX_TEXT_CHARS:
            return {
                "ok": False,
                "error": (
                    f"text is longer than {web_bridge.MAX_TEXT_CHARS} characters"
                ),
            }
        operator = self._config.operator_user
        if not operator:
            return {
                "ok": False,
                "error": (
                    "no operator is configured; set the first entry of "
                    "TOPSAILAI_WEIXIN_ALLOWED_USERS so the channel has a recipient"
                ),
            }

        try:
            injected = web_bridge.inject_inbound(self._config, operator, text)
        except web_bridge.BridgeError as error:
            return {"ok": False, "error": str(error)}
        if not injected.get("ok"):
            return {
                "ok": False,
                "error": injected.get("error") or "the listener refused the message",
            }

        try:
            mirrored = web_bridge.send(self._config, operator, text)
        except web_bridge.BridgeError as error:
            return {"ok": True, "mirrored": False, "mirror_error": str(error)}
        if not mirrored.get("ok"):
            return {
                "ok": True,
                "mirrored": False,
                "mirror_error": mirrored.get("error") or "the bridge refused the send",
            }
        return {"ok": True, "mirrored": True}


class WebHandler(BaseHTTPRequestHandler):
    """Serve the page and the two JSON endpoints."""

    server_version = "TopsailAIWeixinWeb/1.0"
    # The channel is a local tool, so the default per-request log line is
    # replaced by the listener-style log the caller supplies.
    channel: WebChannel | None = None
    allowed_hosts: tuple[str, ...] = ()
    log_sink = None

    def log_message(self, format, *args):  # noqa: A002 (stdlib signature)
        """Route the stdlib access log into the channel's own log sink.

        Args:
            format (str): The stdlib format string.
            *args: The format arguments.
        """
        sink = self.log_sink
        if sink is not None:
            sink.write("web: " + (format % args))

    def _host_allowed(self) -> bool:
        """Report whether the request's Host header names an allowed host.

        A page on another origin can reach a loopback port through DNS
        rebinding, so the Host header is checked before any data is served.

        Returns:
            bool: True when the host name is allowed.
        """
        raw = (self.headers.get("Host") or "").strip().lower()
        if not raw:
            return False
        host = raw.rsplit(":", 1)[0] if not raw.startswith("[") else raw.split("]")[0] + "]"
        host = host.strip("[]")
        return host in self.allowed_hosts

    def _send_json(self, status: int, payload: dict) -> None:
        """Write one JSON reply.

        Args:
            status (int): HTTP status code.
            payload (dict): The reply body.
        """
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, status: int, document: str) -> None:
        """Write one HTML reply.

        Args:
            status (int): HTTP status code.
            document (str): The page document.
        """
        body = document.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802 (stdlib naming)
        """Serve the page or the message list."""
        if not self._host_allowed():
            self._send_json(403, {"ok": False, "error": "host not allowed"})
            return
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            self._send_html(200, render_page())
            return
        if path == "/api/messages":
            self._send_json(200, self.channel.messages())
            return
        self._send_json(404, {"ok": False, "error": "not found"})

    def do_POST(self):  # noqa: N802 (stdlib naming)
        """Accept one message to send."""
        if not self._host_allowed():
            self._send_json(403, {"ok": False, "error": "host not allowed"})
            return
        path = self.path.split("?", 1)[0]
        if path != "/api/send":
            self._send_json(404, {"ok": False, "error": "not found"})
            return

        content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0]
        if content_type.strip().lower() != "application/json":
            self._send_json(
                415, {"ok": False, "error": "Content-Type must be application/json"}
            )
            return
        if (self.headers.get(SEND_HEADER) or "").strip() != SEND_HEADER_VALUE:
            self._send_json(
                403,
                {"ok": False, "error": f"missing {SEND_HEADER} header"},
            )
            return

        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            self._send_json(400, {"ok": False, "error": "invalid Content-Length"})
            return
        if length <= 0 or length > MAX_BODY_BYTES:
            self._send_json(
                413, {"ok": False, "error": "request body is empty or too large"}
            )
            return

        raw = self.rfile.read(length)
        try:
            request = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            self._send_json(400, {"ok": False, "error": f"invalid JSON: {error}"})
            return
        if not isinstance(request, dict):
            self._send_json(400, {"ok": False, "error": "request must be a JSON object"})
            return

        result = self.channel.send(request.get("text"))
        self._send_json(200 if result.get("ok") else 400, result)


def build_server(config: WebConfig, log_sink=None) -> ThreadingHTTPServer:
    """Build the HTTP server for one channel run.

    Args:
        config (WebConfig): Resolved web channel configuration.
        log_sink: Optional sink exposing `write(text)`.

    Returns:
        ThreadingHTTPServer: The bound server, ready to serve.
    """
    channel = WebChannel(config)

    class BoundHandler(WebHandler):
        """The handler bound to this channel's configuration."""

        pass

    BoundHandler.channel = channel
    BoundHandler.allowed_hosts = tuple(
        host.lower() for host in config.allowed_hosts
    )
    BoundHandler.log_sink = log_sink

    server = ThreadingHTTPServer((config.host, config.port), BoundHandler)
    server.daemon_threads = True
    return server


def main() -> int:
    """Run the web channel until it is stopped.

    Returns:
        int: Process exit code.
    """
    config = load_config()
    server = build_server(config)
    host, port = server.server_address[:2]
    sys.stderr.write(f"[weixin-web] listening on http://{host}:{port}\n")
    sys.stderr.flush()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
