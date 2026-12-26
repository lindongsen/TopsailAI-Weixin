'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-24
Purpose: Resolve listener configuration from the environment at startup.

Environment variables are read once here and converted into an explicit
object, so no other module in the listener reads process-wide state. The
listener is a separate process, so this is its configuration boundary.
'''

import os
from dataclasses import dataclass

from inbound_validation import (
    DEFAULT_BLOCKED_TEXT_REPLY,
    DEFAULT_BLOCKED_TEXTS,
    DEFAULT_REJECTION_REPLY,
)

DEFAULT_STATE_DIR = os.path.join(os.path.expanduser("~"), ".topsailai-weixin")
DEFAULT_LOG_MAX_BYTES = 5 * 1024 * 1024
DEFAULT_LOG_BACKUPS = 3
DEFAULT_PIPE_WAIT_S = 30.0
DEFAULT_CLI_TIMEOUT_S = 30.0
DEFAULT_RESTART_BACKOFF_S = 5.0
DEFAULT_GRACEFUL_WAIT_S = 10.0
DEFAULT_SESSION_HISTORY_MAX = 5
# A quote of a bot-authored message carries only a msg_id, so the bridge keeps
# a bounded local record of observed messages to resolve it. The bound keeps
# the file small; the oldest entry is dropped when it is exceeded.
DEFAULT_MESSAGE_INDEX_MAX = 200
# WeChat only lets the bot send to a user who messaged it first, and the proof
# is a context token that arrives with each inbound message. Keeping those
# tokens on disk is what makes a restart invisible: without them the reply
# channel stays dead until the operator happens to send a message, even though
# the tokens were observed to stay valid for hours. The bound matches the
# in-memory map so a restart cannot change which conversation is evicted.
DEFAULT_CONTEXT_TOKENS_MAX = 200
DEFAULT_CONTEXT_TOKENS_ENABLED = True
DEFAULT_QUEUE_MAX = 100
# Replies that a transient send failure would otherwise lose are kept in a
# bounded FIFO and resent once the channel answers again. The bound keeps the
# buffer small; the oldest entry is dropped when it is exceeded.
DEFAULT_FAILED_REPLY_MAX = 100
# Seconds during which a text a flush delivered is not sent again, so a retry
# that arrives after the flush carried the text does not duplicate it. The
# default is five minutes; zero disables the record.
DEFAULT_REPLY_DEDUPE_WINDOW_S = 300.0
DEFAULT_PROGRESS_ENABLED = True
# The two per-message receipts (received / delivered) are sent at most once per
# conversation inside this window, so a burst of messages from the operator does
# not flood the chat. The default is five minutes; zero disables the throttle.
DEFAULT_RECEIPT_WINDOW_S = 300.0
# The Agent Cluster CLI is NOT on the service PATH: the systemd unit runs with
# a minimal PATH that holds only the topsailai CLI directory, while the binary
# lives elsewhere. A bare name would fail under systemd, so the absolute path is
# the default and the operator can override it.
DEFAULT_CLUSTER_CLI_PATH = "/opt/agent-cluster/bin/agent-cluster-cli"
# The connect marker decides whether this listener talks to external WeChat at
# all. It exists so one host can run the agent-facing half of the bridge — the
# bridge socket, the inbound intake and the agent delivery — without logging in
# and polling WeChat, which is what a secondary host under failover control
# needs. The marker is a file, not a mode: its presence means "do not connect",
# its absence means "connect", and the switch below turns the whole check off.
# The default is on, so an existing deployment keeps its current behaviour.
DEFAULT_CONNECT_MARKER_ENABLED = True

# The resident session-state watcher polls the cluster listing and reports a
# configured transition through the listener's own delivery path. The Agent
# Cluster `watch --trigger` command cannot do this: it lives in the operator's
# client process and ends on the first keypress, so it is not a resident
# channel. The default interval matches the Endpoint collection interval, which
# is the real resolution of the observation.
DEFAULT_WATCHER_ENABLED = True
DEFAULT_WATCHER_INTERVAL_S = 10.0
# Only the transition that blocks an operator matters by default. A table of
# dozens of sessions changes state constantly, so reporting every transition
# would produce a channel nobody reads.
DEFAULT_WATCHER_TRANSITIONS = "running_to_waiting_input"
# A session that blocks on input often resumes within seconds, so a
# `waiting_input` transition is confirmed once after this delay and only a
# session that is still blocked is reported. Zero delivers without a re-read.
DEFAULT_WATCHER_RECHECK_DELAY_S = 30.0
# A reaction script is operator data, so the default root sits beside the other
# listener state rather than inside the installed package: a deb install
# replaces the package tree, and a reaction must survive that.
DEFAULT_WATCHER_HOOKS_ENABLED = True
DEFAULT_WATCHER_HOOK_TIMEOUT_S = 10.0
DEFAULT_WATCHER_HOOK_BUDGET_S = 30.0
# The failover component owns the primary/secondary role and keeps it in its own
# operator configuration. `/who` reads that one source instead of a second
# spelling, so the answer cannot disagree with the coordinator. The path is the
# failover package's install path, which is a product default rather than a site
# value; an operator who installed it elsewhere overrides it.
DEFAULT_FAILOVER_ENV_PATH = "/opt/topsailai-weixin-failover/config/failover.env"
# Inbound media is decrypted and written here, then pruned by age. The seam
# carries text only, so a file path is the only way to hand media over. The
# default is 30 days, because a received file must outlive the conversation
# that produced it; an hour destroyed it before a human could act on it.
DEFAULT_MEDIA_MAX_AGE_S = 2592000.0
DEFAULT_MEDIA_TIMEOUT_S = 30.0
DEFAULT_CDN_BASE_URL = "https://novac2c.cdn.weixin.qq.com/c2c"
# A short video is larger than an image, so it gets its own bound. Both caps
# stay explicit: an unbounded download would let one message exhaust memory.
DEFAULT_MEDIA_MAX_BYTES = 20 * 1024 * 1024
DEFAULT_VIDEO_MAX_BYTES = 64 * 1024 * 1024
# Shorter than the poll budget on purpose: a hung cluster call must not stall
# the long poll that keeps the conversation alive.
DEFAULT_CLUSTER_TIMEOUT_S = 10.0
DEFAULT_CLUSTER_CONFIRM_TTL_S = 120.0
# `/load` reads a handful of kernel counters, so its budget is short: a probe
# that has not answered in two seconds is a stalled host, and the reply must
# still reach the operator with the gap named.
DEFAULT_LOAD_TIMEOUT_S = 2.0
# `/ac` drives an interactive REPL, so the command is named rather than pinned to
# one absolute path: the operator asked for the default `topsailai2` to work
# without configuring anything. The name is resolved to an absolute path at use
# time, and a name that cannot be resolved is reported instead of substituted.
DEFAULT_AC_CLI_NAME = "topsailai2"
DEFAULT_AC_TMUX_NAME = "tmux"
# A REPL command may legitimately take longer than a one-shot cluster call, so
# this budget is larger than the cluster timeout. It stays bounded because a
# command that never returns must not hold the conversation forever.
DEFAULT_AC_TIMEOUT_S = 30.0
DEFAULT_AC_OUTPUT_MAX_CHARS = 3500
# tmux scrollback bound. The pane history is captured on every command, so an
# unbounded history would grow memory and capture time without limit.
DEFAULT_AC_HISTORY_LIMIT = 2000
# The operator sometimes sends one character or one word by accident, which
# costs a full agent turn. The guard is on by default because that accident is
# the normal case, and it stays configurable so an operator who wants every
# keystroke delivered can turn it off.
DEFAULT_SHORT_MESSAGE_GUARD = True


@dataclass
class ListenerConfig:
    """Resolved configuration for one listener run."""

    state_dir: str
    socket_path: str
    token_path: str
    log_path: str
    log_max_bytes: int
    log_backups: int
    allowed_users: tuple[str, ...]
    base_url: str
    workspace: str = ""
    # The single operator this bridge may address when no WeChat conversation is
    # waiting. It is the first allowlisted user, which is the same convention the
    # cluster watch trigger already uses to pick its recipient, so the concept
    # needs no second spelling. An empty allowlist accepts everyone, so there is
    # no single operator and the fallback stays disabled instead of guessing one.
    operator_user: str = ""
    agent_target_path: str = ""
    session_history_path: str = ""
    session_history_max: int = DEFAULT_SESSION_HISTORY_MAX
    pipe_wait_s: float = DEFAULT_PIPE_WAIT_S
    cli_timeout_s: float = DEFAULT_CLI_TIMEOUT_S
    restart_backoff_s: float = DEFAULT_RESTART_BACKOFF_S
    graceful_wait_s: float = DEFAULT_GRACEFUL_WAIT_S
    queue_max: int = DEFAULT_QUEUE_MAX
    # Whether the connect marker file is consulted at all. Off means the
    # listener always connects, which is the behaviour before the marker existed.
    connect_marker_enabled: bool = DEFAULT_CONNECT_MARKER_ENABLED
    # Path of the connect marker file. Its presence means "do not connect to
    # external WeChat"; its absence means "connect".
    connect_marker_path: str = ""
    # Bound of the failed-reply cache: replies that a transient send failure
    # would otherwise lose are kept here and resent once the channel recovers.
    failed_reply_max: int = DEFAULT_FAILED_REPLY_MAX
    # Seconds during which a text a flush delivered is not sent again, so a
    # retry that arrives after the flush carried the text does not duplicate
    # it. Zero disables the record.
    reply_dedupe_window_s: float = DEFAULT_REPLY_DEDUPE_WINDOW_S
    progress_enabled: bool = DEFAULT_PROGRESS_ENABLED
    # Seconds during which a receipt already sent to a conversation is not sent
    # again. Zero disables the throttle, so every receipt is sent as before.
    receipt_window_s: float = DEFAULT_RECEIPT_WINDOW_S
    media_dir: str = ""
    outbound_media_dirs: tuple[str, ...] = ()
    message_index_path: str = ""
    message_index_max: int = DEFAULT_MESSAGE_INDEX_MAX
    # Reply tokens are persisted so a restart does not kill the reply channel.
    # The file holds a credential that authorises sending to a conversation, so
    # it is owner-only and the operator can turn persistence off entirely.
    context_tokens_path: str = ""
    context_tokens_max: int = DEFAULT_CONTEXT_TOKENS_MAX
    context_tokens_enabled: bool = DEFAULT_CONTEXT_TOKENS_ENABLED
    cdn_base_url: str = DEFAULT_CDN_BASE_URL
    media_max_age_s: float = DEFAULT_MEDIA_MAX_AGE_S
    media_timeout_s: float = DEFAULT_MEDIA_TIMEOUT_S
    media_max_bytes: int = DEFAULT_MEDIA_MAX_BYTES
    video_max_bytes: int = DEFAULT_VIDEO_MAX_BYTES
    cluster_cli_path: str = DEFAULT_CLUSTER_CLI_PATH
    cluster_timeout_s: float = DEFAULT_CLUSTER_TIMEOUT_S
    cluster_confirm_ttl_s: float = DEFAULT_CLUSTER_CONFIRM_TTL_S
    # The failover env file `/who` reads the role from. It is a path, not a
    # role value: the role stays owned by the failover component.
    failover_env_path: str = DEFAULT_FAILOVER_ENV_PATH
    # Total budget of one `/load` probe, in seconds.
    load_timeout_s: float = DEFAULT_LOAD_TIMEOUT_S
    ac_cli_name: str = DEFAULT_AC_CLI_NAME
    ac_tmux_name: str = DEFAULT_AC_TMUX_NAME
    ac_timeout_s: float = DEFAULT_AC_TIMEOUT_S
    ac_output_max_chars: int = DEFAULT_AC_OUTPUT_MAX_CHARS
    ac_history_limit: int = DEFAULT_AC_HISTORY_LIMIT
    short_message_guard: bool = DEFAULT_SHORT_MESSAGE_GUARD
    short_message_reply: str = DEFAULT_REJECTION_REPLY
    blocked_texts: tuple[str, ...] = DEFAULT_BLOCKED_TEXTS
    blocked_text_reply: str = DEFAULT_BLOCKED_TEXT_REPLY
    # Session ids the bridge must refuse for btw injection. Empty means no
    # filter, so a bridge without configuration keeps the original behaviour.
    bridge_exclude_session_ids: tuple[str, ...] = ()
    # The resident session-state watcher: whether it runs, how often it polls,
    # and which transitions it reports. The state file is a diagnostic beside
    # the other listener state.
    watcher_enabled: bool = DEFAULT_WATCHER_ENABLED
    watcher_interval_s: float = DEFAULT_WATCHER_INTERVAL_S
    watcher_transitions: str = DEFAULT_WATCHER_TRANSITIONS
    watcher_state_path: str = ""
    # Seconds to wait before confirming a `waiting_input` transition. Zero
    # delivers the report without a re-read.
    watcher_recheck_delay_s: float = DEFAULT_WATCHER_RECHECK_DELAY_S
    # The reaction scripts bound to a reported transition: whether they run,
    # where they live, and the bounds one dispatch may spend.
    watcher_hooks_enabled: bool = DEFAULT_WATCHER_HOOKS_ENABLED
    watcher_hooks_dir: str = ""
    watcher_hook_timeout_s: float = DEFAULT_WATCHER_HOOK_TIMEOUT_S
    watcher_hook_budget_s: float = DEFAULT_WATCHER_HOOK_BUDGET_S

    @property
    def lock_path(self) -> str:
        """Return the single-instance lock path.

        The lock lives beside the state, not on the socket path, because a
        socket file can be unlinked while its owner keeps polling.

        Returns:
            str: Absolute path of the listener lock file.
        """
        return os.path.join(self.state_dir, "listener.lock")

    @property
    def stop_marker_path(self) -> str:
        """Return the path of the explicit-stop marker.

        systemd sends the same SIGTERM for `systemctl restart` and
        `systemctl stop`, so the signal alone cannot say whether the agent
        should survive. A restart must keep the agent, because it is the session
        the operator is talking to. A real stop is therefore an explicit
        operator action: `scripts/stop.sh` writes this marker before stopping
        the unit, and the listener stops the agent only when it finds it.

        Returns:
            str: Absolute path of the stop marker file.
        """
        return os.path.join(self.state_dir, "stop.requested")

    @property
    def resolved_connect_marker_path(self) -> str:
        """Return the connect marker path, falling back to the state directory.

        The marker is operator data beside the other listener state, so the
        default lives in the state directory and an explicit path wins.

        Returns:
            str: Absolute path of the connect marker file.
        """
        return self.connect_marker_path or os.path.join(
            self.state_dir, "connect.enabled"
        )

    @property
    def ac_socket_path(self) -> str:
        """Return the dedicated tmux socket path for `/ac`.

        The socket is explicit and lives beside the bridge state. The service
        shares the host `/tmp` (`PrivateTmp=no`), so the default `/tmp/tmux-*`
        socket is shared with every other tmux server on the host and a second
        server could appear without anyone noticing. An explicit socket keeps
        the `/ac` terminal a stable identity across a restart.

        Returns:
            str: Absolute path of the `/ac` tmux socket.
        """
        return os.path.join(self.state_dir, "ac.tmux.sock")

    @property
    def ac_state_path(self) -> str:
        """Return the durable `/ac` terminal state record path.

        The record is a diagnostic: liveness is always decided from a public
        tmux query, never from this file.

        Returns:
            str: Absolute path of the `/ac` state record.
        """
        return os.path.join(self.state_dir, "ac.session.json")


def _read_float(name: str, default: float) -> float:
    """Read a positive float from the environment.

    Args:
        name (str): Environment variable name.
        default (float): Value used when unset or invalid.

    Returns:
        float: The resolved value.
    """
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _read_non_negative_float(name: str, default: float) -> float:
    """Read a float that may be zero from the environment.

    A zero value is meaningful for a window that can be switched off, so this
    reader accepts it instead of falling back to the default.

    Args:
        name (str): Environment variable name.
        default (float): Value used when unset or invalid.

    Returns:
        float: The resolved value.
    """
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value >= 0 else default


def _read_int(name: str, default: int) -> int:
    """Read a positive integer from the environment.

    Args:
        name (str): Environment variable name.
        default (int): Value used when unset or invalid.

    Returns:
        int: The resolved value.
    """
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _read_bool(name: str, default: bool) -> bool:
    """Read a boolean flag from the environment.

    A flag is off only for an explicit false spelling, so a typo cannot silently
    disable a feature the operator expected to be on.

    Args:
        name (str): Environment variable name.
        default (bool): Value used when unset.

    Returns:
        bool: The resolved value.
    """
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in ("0", "false", "no", "off"):
        return False
    return True


def _read_allowed_users() -> tuple[str, ...]:
    """Read the optional allowlist of WeChat user ids.

    An empty allowlist means every user who messages the bot is accepted. A
    non-empty allowlist is a hard filter: anyone else is dropped before the
    message reaches the agent.

    Returns:
        tuple[str, ...]: The allowed user ids, or an empty tuple for no filter.
    """
    raw = os.environ.get("TOPSAILAI_WEIXIN_ALLOWED_USERS", "")
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def _read_operator_user() -> str:
    """Read the single operator this bridge may address without a marker.

    The value is the first allowlisted user, which is the same convention the
    cluster watch trigger already uses to resolve its recipient, so the concept
    needs no second spelling and no second configuration key.

    An empty allowlist means every user who messages the bot is accepted, so
    there is no single operator to address. Returning an empty string keeps the
    fallback disabled in that case: addressing the first user who ever messaged
    the bot would be a guess, and the bridge must never guess a recipient.

    Returns:
        str: The operator user id, or an empty string when none is configured.
    """
    allowed = _read_allowed_users()
    return allowed[0] if allowed else ""


def _read_blocked_texts() -> tuple[str, ...]:
    """Read the literal texts that must never be delivered.

    The value is comma-separated, matching the allowlist convention above. An
    empty value falls back to the default list instead of meaning "block
    nothing": an unset variable and a deliberately emptied one are
    indistinguishable here, and silently disabling the rule is the worse
    mistake. An operator who wants every text delivered turns the guard off.

    Returns:
        tuple[str, ...]: The texts to refuse, never empty.
    """
    raw = os.environ.get("TOPSAILAI_WEIXIN_BLOCKED_TEXTS", "")
    parsed = tuple(part.strip() for part in raw.split(",") if part.strip())
    return parsed or DEFAULT_BLOCKED_TEXTS


def _read_outbound_media_dirs(defaults: tuple[str, ...]) -> tuple[str, ...]:
    """Read absolute directories from which the bridge may send media.

    Args:
        defaults (tuple[str, ...]): Safe project-owned roots used when unset.

    Returns:
        tuple[str, ...]: Absolute configured roots with duplicates removed.
    """
    raw = os.environ.get("TOPSAILAI_WEIXIN_OUTBOUND_MEDIA_DIRS", "")
    values = tuple(part.strip() for part in raw.split(",") if part.strip())
    selected = values or defaults
    absolute = []
    for value in selected:
        path = os.path.abspath(os.path.expanduser(value))
        if path not in absolute:
            absolute.append(path)
    return tuple(absolute)


def _read_bridge_exclude_session_ids() -> tuple[str, ...]:
    """Read the session ids the bridge must refuse for btw injection.

    The value is comma-separated, matching the allowlist convention above. An
    empty value means no filter, so a bridge without configuration keeps the
    original behaviour of delivering every request.

    Returns:
        tuple[str, ...]: The excluded session ids, possibly empty.
    """
    raw = os.environ.get("TOPSAILAI_WEIXIN_BRIDGE_EXCLUDE_SESSION_IDS", "")
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def load_config() -> ListenerConfig:
    """Build the listener configuration from the environment.

    Returns:
        ListenerConfig: The resolved configuration.
    """
    state_dir = os.environ.get("TOPSAILAI_WEIXIN_STATE_DIR") or DEFAULT_STATE_DIR
    socket_path = (
        os.environ.get("TOPSAILAI_WEIXIN_BRIDGE_SOCKET")
        or os.path.join(state_dir, "bridge.sock")
    )
    token_path = (
        os.environ.get("TOPSAILAI_WEIXIN_TOKEN_PATH")
        or os.path.join(state_dir, "credentials.json")
    )
    log_path = (
        os.environ.get("TOPSAILAI_WEIXIN_LOG_PATH")
        or os.path.join(state_dir, "listener.log")
    )
    workspace = (
        os.environ.get("TOPSAILAI_WEIXIN_WORKSPACE")
        or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "workspace")
    )
    agent_target_path = (
        os.environ.get("TOPSAILAI_WEIXIN_AGENT_TARGET_PATH")
        or os.path.join(state_dir, "agent.target.json")
    )
    # History lives in its own file: agent.target.json is deleted as soon as the
    # session it names is gone, so it cannot carry a record of past sessions.
    session_history_path = (
        os.environ.get("TOPSAILAI_WEIXIN_SESSION_HISTORY_PATH")
        or os.path.join(state_dir, "agent.sessions.json")
    )
    cluster_cli_path = (
        os.environ.get("TOPSAILAI_WEIXIN_CLUSTER_CLI_PATH") or DEFAULT_CLUSTER_CLI_PATH
    )
    failover_env_path = (
        os.environ.get("TOPSAILAI_WEIXIN_FAILOVER_ENV_PATH")
        or DEFAULT_FAILOVER_ENV_PATH
    )
    media_dir = (
        os.environ.get("TOPSAILAI_WEIXIN_MEDIA_DIR")
        or os.path.join(state_dir, "media")
    )
    # A quote of a bot-authored message carries only a msg_id, so the bridge
    # keeps its own bounded record of observed messages to resolve it.
    message_index_path = (
        os.environ.get("TOPSAILAI_WEIXIN_MESSAGE_INDEX_PATH")
        or os.path.join(state_dir, "messages.json")
    )
    # Reply tokens live in their own file so a restart can restore the reply
    # channel without waiting for the next inbound message.
    context_tokens_path = (
        os.environ.get("TOPSAILAI_WEIXIN_CONTEXT_TOKENS_PATH")
        or os.path.join(state_dir, "context.tokens.json")
    )
    # The connect marker is operator data beside the other listener state, so
    # its default lives in the state directory and an explicit path wins.
    connect_marker_path = (
        os.environ.get("TOPSAILAI_WEIXIN_CONNECT_MARKER_PATH")
        or os.path.join(state_dir, "connect.enabled")
    )
    # `/ac` runs a command by name, not by path: the operator asked for the
    # default `topsailai2` to work without configuring a path. The name is
    # resolved to an absolute path at use time, so a missing command is reported
    # to the operator instead of being silently replaced by a different program.
    ac_cli_name = (
        os.environ.get("TOPSAILAI_WEIXIN_AC_CLI_NAME") or DEFAULT_AC_CLI_NAME
    )
    ac_tmux_name = (
        os.environ.get("TOPSAILAI_WEIXIN_AC_TMUX_NAME") or DEFAULT_AC_TMUX_NAME
    )
    # The watcher's state file is a diagnostic beside the other listener state,
    # so it defaults into the state directory rather than a second location.
    watcher_state_path = (
        os.environ.get("TOPSAILAI_WEIXIN_WATCHER_STATE_PATH")
        or os.path.join(state_dir, "cluster_watcher.json")
    )
    # Reaction scripts are operator data, so the default root sits beside the
    # state directory rather than inside the installed package: a deb install
    # replaces the package tree, and a reaction must survive that.
    watcher_hooks_dir = (
        os.environ.get("TOPSAILAI_WEIXIN_WATCHER_HOOKS_DIR")
        or os.path.join(state_dir, "state_hooks")
    )

    return ListenerConfig(
        state_dir=state_dir,
        socket_path=socket_path,
        token_path=token_path,
        log_path=log_path,
        log_max_bytes=_read_int(
            "TOPSAILAI_WEIXIN_LOG_MAX_BYTES", DEFAULT_LOG_MAX_BYTES
        ),
        log_backups=_read_int("TOPSAILAI_WEIXIN_LOG_BACKUPS", DEFAULT_LOG_BACKUPS),
        allowed_users=_read_allowed_users(),
        operator_user=_read_operator_user(),
        base_url=os.environ.get("TOPSAILAI_WEIXIN_BASE_URL", ""),
        workspace=workspace,
        agent_target_path=agent_target_path,
        session_history_path=session_history_path,
        session_history_max=_read_int(
            "TOPSAILAI_WEIXIN_SESSION_HISTORY_MAX", DEFAULT_SESSION_HISTORY_MAX
        ),
        pipe_wait_s=_read_float(
            "TOPSAILAI_WEIXIN_PIPE_WAIT_S", DEFAULT_PIPE_WAIT_S
        ),
        cli_timeout_s=_read_float(
            "TOPSAILAI_WEIXIN_CLI_TIMEOUT_S", DEFAULT_CLI_TIMEOUT_S
        ),
        restart_backoff_s=_read_float(
            "TOPSAILAI_WEIXIN_RESTART_BACKOFF_S", DEFAULT_RESTART_BACKOFF_S
        ),
        graceful_wait_s=_read_float(
            "TOPSAILAI_WEIXIN_GRACEFUL_WAIT_S", DEFAULT_GRACEFUL_WAIT_S
        ),
        queue_max=_read_int("TOPSAILAI_WEIXIN_QUEUE_MAX", DEFAULT_QUEUE_MAX),
        failed_reply_max=_read_int(
            "TOPSAILAI_WEIXIN_FAILED_REPLY_MAX", DEFAULT_FAILED_REPLY_MAX
        ),
        reply_dedupe_window_s=_read_non_negative_float(
            "TOPSAILAI_WEIXIN_REPLY_DEDUPE_WINDOW_S",
            DEFAULT_REPLY_DEDUPE_WINDOW_S,
        ),
        progress_enabled=_read_bool(
            "TOPSAILAI_WEIXIN_PROGRESS", DEFAULT_PROGRESS_ENABLED
        ),
        receipt_window_s=_read_non_negative_float(
            "TOPSAILAI_WEIXIN_RECEIPT_WINDOW_S", DEFAULT_RECEIPT_WINDOW_S
        ),
        short_message_guard=_read_bool(
            "TOPSAILAI_WEIXIN_SHORT_MESSAGE_GUARD", DEFAULT_SHORT_MESSAGE_GUARD
        ),
        # An empty value falls back to the default, because a rejection reply the
        # operator cannot read is worse than the built-in wording.
        short_message_reply=(
            os.environ.get("TOPSAILAI_WEIXIN_SHORT_MESSAGE_REPLY", "").strip()
            or DEFAULT_REJECTION_REPLY
        ),
        blocked_texts=_read_blocked_texts(),
        # An empty value falls back to the default for the same reason as the
        # short-message reply: a refusal the operator cannot read is worse than
        # the built-in wording.
        blocked_text_reply=(
            os.environ.get("TOPSAILAI_WEIXIN_BLOCKED_TEXT_REPLY", "").strip()
            or DEFAULT_BLOCKED_TEXT_REPLY
        ),
        bridge_exclude_session_ids=_read_bridge_exclude_session_ids(),
        media_dir=media_dir,
        outbound_media_dirs=_read_outbound_media_dirs((workspace, media_dir)),
        message_index_path=message_index_path,
        message_index_max=_read_int(
            "TOPSAILAI_WEIXIN_MESSAGE_INDEX_MAX", DEFAULT_MESSAGE_INDEX_MAX
        ),
        context_tokens_path=context_tokens_path,
        context_tokens_max=_read_int(
            "TOPSAILAI_WEIXIN_CONTEXT_TOKENS_MAX", DEFAULT_CONTEXT_TOKENS_MAX
        ),
        context_tokens_enabled=_read_bool(
            "TOPSAILAI_WEIXIN_CONTEXT_TOKENS", DEFAULT_CONTEXT_TOKENS_ENABLED
        ),
        cdn_base_url=(
            os.environ.get("TOPSAILAI_WEIXIN_CDN_BASE_URL") or DEFAULT_CDN_BASE_URL
        ),
        media_max_age_s=_read_float(
            "TOPSAILAI_WEIXIN_MEDIA_MAX_AGE_S", DEFAULT_MEDIA_MAX_AGE_S
        ),
        media_timeout_s=_read_float(
            "TOPSAILAI_WEIXIN_MEDIA_TIMEOUT_S", DEFAULT_MEDIA_TIMEOUT_S
        ),
        media_max_bytes=_read_int(
            "TOPSAILAI_WEIXIN_MEDIA_MAX_BYTES", DEFAULT_MEDIA_MAX_BYTES
        ),
        video_max_bytes=_read_int(
            "TOPSAILAI_WEIXIN_VIDEO_MAX_BYTES", DEFAULT_VIDEO_MAX_BYTES
        ),
        cluster_cli_path=cluster_cli_path,
        failover_env_path=failover_env_path,
        load_timeout_s=_read_float(
            "TOPSAILAI_WEIXIN_LOAD_TIMEOUT_S", DEFAULT_LOAD_TIMEOUT_S
        ),
        cluster_timeout_s=_read_float(
            "TOPSAILAI_WEIXIN_CLUSTER_TIMEOUT_S", DEFAULT_CLUSTER_TIMEOUT_S
        ),
        cluster_confirm_ttl_s=_read_float(
            "TOPSAILAI_WEIXIN_CLUSTER_CONFIRM_TTL_S", DEFAULT_CLUSTER_CONFIRM_TTL_S
        ),
        ac_cli_name=ac_cli_name,
        ac_tmux_name=ac_tmux_name,
        ac_timeout_s=_read_float("TOPSAILAI_WEIXIN_AC_TIMEOUT_S", DEFAULT_AC_TIMEOUT_S),
        ac_output_max_chars=_read_int(
            "TOPSAILAI_WEIXIN_AC_OUTPUT_MAX_CHARS", DEFAULT_AC_OUTPUT_MAX_CHARS
        ),
        ac_history_limit=_read_int(
            "TOPSAILAI_WEIXIN_AC_HISTORY_LIMIT", DEFAULT_AC_HISTORY_LIMIT
        ),
        connect_marker_enabled=_read_bool(
            "TOPSAILAI_WEIXIN_CONNECT_MARKER", DEFAULT_CONNECT_MARKER_ENABLED
        ),
        connect_marker_path=connect_marker_path,
        watcher_enabled=_read_bool(
            "TOPSAILAI_WEIXIN_WATCHER_ENABLED", DEFAULT_WATCHER_ENABLED
        ),
        watcher_interval_s=_read_float(
            "TOPSAILAI_WEIXIN_WATCHER_INTERVAL_S", DEFAULT_WATCHER_INTERVAL_S
        ),
        watcher_transitions=(
            os.environ.get("TOPSAILAI_WEIXIN_WATCHER_TRANSITIONS", "").strip()
            or DEFAULT_WATCHER_TRANSITIONS
        ),
        watcher_state_path=watcher_state_path,
        watcher_recheck_delay_s=_read_non_negative_float(
            "TOPSAILAI_WEIXIN_WATCHER_RECHECK_DELAY_S",
            DEFAULT_WATCHER_RECHECK_DELAY_S,
        ),
        watcher_hooks_enabled=_read_bool(
            "TOPSAILAI_WEIXIN_WATCHER_HOOKS_ENABLED", DEFAULT_WATCHER_HOOKS_ENABLED
        ),
        watcher_hooks_dir=watcher_hooks_dir,
        watcher_hook_timeout_s=_read_float(
            "TOPSAILAI_WEIXIN_WATCHER_HOOK_TIMEOUT_S", DEFAULT_WATCHER_HOOK_TIMEOUT_S
        ),
        watcher_hook_budget_s=_read_float(
            "TOPSAILAI_WEIXIN_WATCHER_HOOK_BUDGET_S", DEFAULT_WATCHER_HOOK_BUDGET_S
        ),
    )
