'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-12-26
Purpose: Resolve the web channel configuration from the environment at startup.

The web channel is a separate process beside the listener, so it has its own
configuration boundary: environment variables are read once here and converted
into an explicit object, and no other module in `web/` reads process-wide state.

The channel introduces no user identity. The single recipient it may address is
the configured operator, which is the first entry of
`TOPSAILAI_WEIXIN_ALLOWED_USERS` — the same convention the listener and the
hooks already use, so the concept needs no second spelling and no second key.
An empty allowlist leaves no operator, and the channel then refuses to send
instead of guessing a recipient.
'''

import os
from dataclasses import dataclass

# Loopback by default: the channel has no login, so it must not be reachable
# from another host unless the operator deliberately binds one.
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8787
# The bridge refuses a `recent` limit above 50, so the page cannot ask for more.
DEFAULT_MAX_MESSAGES = 50
DEFAULT_TIMEOUT_MS = 15000
# Host names the channel answers to. A request whose Host header is not in this
# set is refused, because a page on another origin could otherwise reach the
# loopback port through DNS rebinding and read the conversation.
DEFAULT_ALLOWED_HOSTS = ("localhost", "127.0.0.1", "::1")


@dataclass(frozen=True)
class WebConfig:
    """Resolved configuration for one web channel run."""

    host: str
    port: int
    max_messages: int
    bridge_socket: str
    bridge_timeout_s: float
    operator_user: str
    allowed_hosts: tuple[str, ...]


def _read_port(name: str, default: int) -> int:
    """Read a TCP port from the environment.

    Args:
        name (str): Environment variable name.
        default (int): Value used when unset or invalid.

    Returns:
        int: The resolved port, always inside 1..65535.
    """
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if 1 <= value <= 65535 else default


def _read_max_messages(name: str, default: int) -> int:
    """Read the page's message bound from the environment.

    The bridge refuses a `recent` limit above 50, so a larger value is clamped
    instead of producing a request the bridge would reject.

    Args:
        name (str): Environment variable name.
        default (int): Value used when unset or invalid.

    Returns:
        int: The resolved bound, always inside 1..50.
    """
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    if value < 1:
        return default
    return min(value, 50)


def _read_timeout_s(name: str, default_ms: int) -> float:
    """Read the bridge timeout in milliseconds and convert it to seconds.

    Args:
        name (str): Environment variable name.
        default_ms (int): Value used when unset or invalid.

    Returns:
        float: The resolved timeout in seconds.
    """
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default_ms / 1000.0
    try:
        value = int(raw)
    except ValueError:
        return default_ms / 1000.0
    if value <= 0:
        return default_ms / 1000.0
    return value / 1000.0


def _read_allowed_hosts() -> tuple[str, ...]:
    """Read the host names the channel answers to.

    An empty value falls back to the loopback names instead of disabling the
    check: an unset variable and a deliberately emptied one are
    indistinguishable here, and silently disabling a guard is the worse
    mistake.

    Returns:
        tuple[str, ...]: The allowed host names, never empty.
    """
    raw = os.environ.get("TOPSAILAI_WEIXIN_WEB_ALLOWED_HOSTS", "")
    parsed = tuple(part.strip().lower() for part in raw.split(",") if part.strip())
    return parsed or DEFAULT_ALLOWED_HOSTS


def _read_operator_user() -> str:
    """Read the single recipient this channel may address.

    The value is the first allowlisted user, which is the same convention the
    listener and the hooks use to resolve the operator. An empty allowlist
    accepts everyone, so there is no single operator to address; returning an
    empty string keeps the send path refused instead of guessing one.

    Returns:
        str: The operator user id, or an empty string when none is configured.
    """
    raw = os.environ.get("TOPSAILAI_WEIXIN_ALLOWED_USERS", "")
    for part in raw.replace(";", ",").split(","):
        if part.strip():
            return part.strip()
    return ""


def load_config() -> WebConfig:
    """Build the web channel configuration from the environment.

    Returns:
        WebConfig: The resolved configuration.
    """
    state_dir = os.environ.get("TOPSAILAI_WEIXIN_STATE_DIR") or os.path.join(
        os.path.expanduser("~"), ".topsailai-weixin"
    )
    socket_path = (
        os.environ.get("TOPSAILAI_WEIXIN_BRIDGE_SOCKET")
        or os.path.join(state_dir, "bridge.sock")
    )
    host = (os.environ.get("TOPSAILAI_WEIXIN_WEB_HOST") or "").strip() or DEFAULT_HOST

    return WebConfig(
        host=host,
        port=_read_port("TOPSAILAI_WEIXIN_WEB_PORT", DEFAULT_PORT),
        max_messages=_read_max_messages(
            "TOPSAILAI_WEIXIN_WEB_MAX_MESSAGES", DEFAULT_MAX_MESSAGES
        ),
        bridge_socket=socket_path,
        bridge_timeout_s=_read_timeout_s(
            "TOPSAILAI_WEIXIN_TIMEOUT_MS", DEFAULT_TIMEOUT_MS
        ),
        operator_user=_read_operator_user(),
        allowed_hosts=_read_allowed_hosts(),
    )
