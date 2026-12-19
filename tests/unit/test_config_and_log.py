'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-24
Purpose: Unit tests for listener configuration and bounded log rotation.

Configuration is read once at the process boundary, so these tests pin the
defaults and the fallback behaviour for invalid values. Rotation tests pin the
bounded disk usage, because an unbounded log eventually fills the disk.
'''

import os

import config
import rotating_log
import weixin_media


def test_defaults_are_usable(monkeypatch):
    for name in (
        "TOPSAILAI_WEIXIN_STATE_DIR",
        "TOPSAILAI_WEIXIN_BRIDGE_SOCKET",
        "TOPSAILAI_WEIXIN_TOKEN_PATH",
        "TOPSAILAI_WEIXIN_LOG_PATH",
        "TOPSAILAI_WEIXIN_ALLOWED_USERS",
        "TOPSAILAI_WEIXIN_BASE_URL",
    ):
        monkeypatch.delenv(name, raising=False)

    resolved = config.load_config()
    assert resolved.socket_path.endswith("bridge.sock")
    assert resolved.token_path.endswith("credentials.json")
    assert resolved.pipe_wait_s == config.DEFAULT_PIPE_WAIT_S
    assert resolved.log_max_bytes == config.DEFAULT_LOG_MAX_BYTES
    assert resolved.log_backups == config.DEFAULT_LOG_BACKUPS
    assert resolved.allowed_users == ()


def test_invalid_numbers_fall_back(monkeypatch):
    monkeypatch.setenv("TOPSAILAI_WEIXIN_PIPE_WAIT_S", "not-a-number")
    monkeypatch.setenv("TOPSAILAI_WEIXIN_LOG_MAX_BYTES", "-5")
    monkeypatch.setenv("TOPSAILAI_WEIXIN_LOG_BACKUPS", "0")

    resolved = config.load_config()
    assert resolved.pipe_wait_s == config.DEFAULT_PIPE_WAIT_S
    assert resolved.log_max_bytes == config.DEFAULT_LOG_MAX_BYTES
    assert resolved.log_backups == config.DEFAULT_LOG_BACKUPS


def test_agent_target_path_is_configurable(monkeypatch):
    """The target record must be relocatable for a test or a second instance."""
    monkeypatch.setenv(
        "TOPSAILAI_WEIXIN_AGENT_TARGET_PATH", "/tmp/custom/agent.target.json"
    )

    resolved = config.load_config()
    assert resolved.agent_target_path == "/tmp/custom/agent.target.json"


def test_agent_target_path_defaults_beside_the_state(monkeypatch):
    """Without an override the record lives in the state directory."""
    monkeypatch.delenv("TOPSAILAI_WEIXIN_AGENT_TARGET_PATH", raising=False)
    monkeypatch.setenv("TOPSAILAI_WEIXIN_STATE_DIR", "/tmp/state-dir")

    resolved = config.load_config()
    assert resolved.agent_target_path == "/tmp/state-dir/agent.target.json"


def test_cli_timeout_is_configurable(monkeypatch):
    """A launch can be slower than one pipe write, so its bound is separate."""
    monkeypatch.setenv("TOPSAILAI_WEIXIN_CLI_TIMEOUT_S", "45")

    resolved = config.load_config()
    assert resolved.cli_timeout_s == 45.0


def test_cli_timeout_falls_back(monkeypatch):
    """An invalid CLI timeout must not become zero and fail every call."""
    monkeypatch.setenv("TOPSAILAI_WEIXIN_CLI_TIMEOUT_S", "-1")

    resolved = config.load_config()
    assert resolved.cli_timeout_s == config.DEFAULT_CLI_TIMEOUT_S


def test_graceful_wait_is_configurable(monkeypatch):
    """A slow host may need longer than the default to confirm the exit."""
    monkeypatch.setenv("TOPSAILAI_WEIXIN_GRACEFUL_WAIT_S", "25")

    resolved = config.load_config()
    assert resolved.graceful_wait_s == 25.0


def test_graceful_wait_falls_back(monkeypatch):
    """An invalid wait must not become zero and skip the exit confirmation."""
    monkeypatch.setenv("TOPSAILAI_WEIXIN_GRACEFUL_WAIT_S", "0")

    resolved = config.load_config()
    assert resolved.graceful_wait_s == config.DEFAULT_GRACEFUL_WAIT_S


def test_media_max_age_default_is_thirty_days(monkeypatch):
    """A received file must outlive the conversation that produced it.

    One hour destroyed a payload before a human could forward or re-read it, so
    the default is 30 days. The value stays a bound: the store is still pruned.
    """
    monkeypatch.delenv("TOPSAILAI_WEIXIN_MEDIA_MAX_AGE_S", raising=False)

    resolved = config.load_config()
    assert config.DEFAULT_MEDIA_MAX_AGE_S == 2592000.0
    assert resolved.media_max_age_s == 2592000.0


def test_media_max_age_is_configurable(monkeypatch):
    """The retention stays an operator decision, not a hardcoded constant."""
    monkeypatch.setenv("TOPSAILAI_WEIXIN_MEDIA_MAX_AGE_S", "60")

    resolved = config.load_config()
    assert resolved.media_max_age_s == 60.0


def test_media_max_age_falls_back_when_not_positive(monkeypatch):
    """A zero or negative age would delete every file on the next write."""
    for raw in ("0", "-1", "not-a-number"):
        monkeypatch.setenv("TOPSAILAI_WEIXIN_MEDIA_MAX_AGE_S", raw)

        resolved = config.load_config()
        assert resolved.media_max_age_s == config.DEFAULT_MEDIA_MAX_AGE_S


def test_media_max_age_default_matches_the_media_store():
    """One fact, one value: the config and the store must not drift apart."""
    assert weixin_media.DEFAULT_MEDIA_MAX_AGE_S == config.DEFAULT_MEDIA_MAX_AGE_S


def test_allowlist_is_parsed_and_trimmed(monkeypatch):
    monkeypatch.setenv(
        "TOPSAILAI_WEIXIN_ALLOWED_USERS", " user-a , user-b ,, "
    )
    assert config.load_config().allowed_users == ("user-a", "user-b")


def test_lock_path_lives_beside_the_state(tmp_path):
    resolved = config.ListenerConfig(
        state_dir=str(tmp_path),
        socket_path=str(tmp_path / "bridge.sock"),
        token_path=str(tmp_path / "credentials.json"),
        log_path=str(tmp_path / "listener.log"),
        log_max_bytes=1024,
        log_backups=1,
        allowed_users=(),
        base_url="",
    )
    assert resolved.lock_path == str(tmp_path / "listener.lock")


def test_log_rotates_and_keeps_bounded_backups(tmp_path):
    log_path = str(tmp_path / "listener.log")
    log = rotating_log.RotatingLog(log_path, max_bytes=200, backups=2)

    for index in range(60):
        log.write(f"line {index} " + "x" * 20)

    files = sorted(
        name for name in os.listdir(tmp_path) if name.startswith("listener.log")
    )
    assert len(files) <= 3
    assert os.path.getsize(log_path) < 400


def test_log_creates_missing_directory(tmp_path):
    log_path = str(tmp_path / "nested" / "listener.log")
    log = rotating_log.RotatingLog(log_path, max_bytes=1024, backups=1)
    log.write("hello")
    assert os.path.exists(log_path)


def test_log_survives_unwritable_path(tmp_path):
    log = rotating_log.RotatingLog(
        str(tmp_path / "missing-dir" / "x.log"), max_bytes=1024, backups=1
    )
    log._path = str(tmp_path / "no-such-dir" / "x.log")
    log.write("hello")


def test_systemd_preserves_complete_hook_bindings():
    """Quoted Environment values must keep hook options in one variable."""
    project_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    unit_path = os.path.join(project_dir, "deploy", "topsailai-weixin.service")
    with open(unit_path, "r", encoding="utf-8") as handle:
        unit = handle.read()

    expected_keys = (
        "TOPSAILAI_WEIXIN_STATE_DIR,"
        "TOPSAILAI_WEIXIN_BRIDGE_SOCKET,"
        "TOPSAILAI_WEIXIN_TIMEOUT_MS"
    )
    assert (
        'Environment="TOPSAILAI_HOOK_SCRIPTS_POST_FINAL_ANSWER='
        '__PROJECT_DIR__/hooks/weixin_reply.py timeout=20 env_keys='
        f'{expected_keys}"'
    ) in unit
    assert (
        'Environment="TOPSAILAI_HOOK_SCRIPTS_BEFORE_INPUT_MESSAGE='
        '__PROJECT_DIR__/hooks/weixin_notice.py timeout=10 env_keys='
        f'{expected_keys}"'
    ) in unit
    assert (
        'Environment="TOPSAILAI_HOOK_SCRIPTS_BEFORE_INPUT_YES='
        '__PROJECT_DIR__/hooks/weixin_notice.py timeout=10 env_keys='
        f'{expected_keys}"'
    ) in unit


def test_operator_user_is_the_first_allowlisted_user(monkeypatch):
    """One operator, one spelling: reuse the allowlist instead of a new key.

    The cluster watch trigger already resolves its recipient as the first
    allowlisted user, so the bridge uses the same convention rather than
    introducing a second configuration key for the same concept.
    """
    monkeypatch.setenv("TOPSAILAI_WEIXIN_ALLOWED_USERS", " user-a , user-b ")
    assert config.load_config().operator_user == "user-a"


def test_operator_user_is_empty_without_an_allowlist(monkeypatch):
    """An empty allowlist accepts everyone, so there is no single operator.

    Returning an empty string keeps the fallback disabled instead of guessing
    the first user who ever messaged the bot.
    """
    monkeypatch.delenv("TOPSAILAI_WEIXIN_ALLOWED_USERS", raising=False)
    assert config.load_config().operator_user == ""


def test_bridge_exclude_session_ids_is_parsed_and_trimmed(monkeypatch):
    """The bridge filter list follows the allowlist csv convention."""
    monkeypatch.setenv(
        "TOPSAILAI_WEIXIN_BRIDGE_EXCLUDE_SESSION_IDS",
        " wa-self , wa-other ,, ",
    )
    assert config.load_config().bridge_exclude_session_ids == (
        "wa-self",
        "wa-other",
    )


def test_bridge_exclude_session_ids_defaults_to_empty(monkeypatch):
    """No configuration means no filter, keeping the original behaviour."""
    monkeypatch.delenv(
        "TOPSAILAI_WEIXIN_BRIDGE_EXCLUDE_SESSION_IDS", raising=False
    )
    assert config.load_config().bridge_exclude_session_ids == ()


def test_outbound_media_dirs_default_to_workspace_and_media(monkeypatch, tmp_path):
    """Outbound media defaults must stay within bridge-owned working roots."""
    workspace = tmp_path / "workspace"
    state_dir = tmp_path / "state"
    monkeypatch.setenv("TOPSAILAI_WEIXIN_WORKSPACE", str(workspace))
    monkeypatch.setenv("TOPSAILAI_WEIXIN_STATE_DIR", str(state_dir))
    monkeypatch.delenv("TOPSAILAI_WEIXIN_OUTBOUND_MEDIA_DIRS", raising=False)
    resolved = config.load_config()
    assert resolved.outbound_media_dirs == (
        str(workspace.resolve()),
        str((state_dir / "media").resolve()),
    )


def test_outbound_media_dirs_are_absolute_deduplicated_paths(monkeypatch, tmp_path):
    """Configured roots are normalised once at the configuration boundary."""
    first = tmp_path / "first"
    second = tmp_path / "second"
    monkeypatch.setenv(
        "TOPSAILAI_WEIXIN_OUTBOUND_MEDIA_DIRS",
        f"{first},{second},{first}",
    )
    resolved = config.load_config()
    assert resolved.outbound_media_dirs == (
        str(first.resolve()),
        str(second.resolve()),
    )
