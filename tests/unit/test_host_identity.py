'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-12-22
Purpose: Unit tests for the `/who` host identity source.

The role is owned by the failover component, so these tests pin the two rules
that keep the answer honest:

1. A missing, unreadable, or unknown role is reported as not reported, never as
   the primary role, because absence is not evidence of primary.
2. The failover env file also carries the shared secret, so only the role line
   may be read; the secret must never reach the reply or a log line.

A control test fails when `/who` is removed from the registry or the module is
dropped from the package allowlist, so the suite cannot pass by doing nothing.
'''

import os
import socket

import pytest

import host_identity
import slash_commands

PROJECT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
MAKEFILE_PATH = os.path.join(PROJECT_DIR, "Makefile")
HOST_IDENTITY_PATH = os.path.join(PROJECT_DIR, "listener", "host_identity.py")

SECRET_VALUE = "s3cr3t-shared-value"


def _env_file(tmp_path, body: str):
    """Write a failover env file and return its path.

    Args:
        tmp_path (pathlib.Path): Per-test temporary directory.
        body (str): The file content.

    Returns:
        str: Absolute path of the written file.
    """
    path = tmp_path / "failover.env"
    path.write_text(body, encoding="utf-8")
    return str(path)


def test_read_role_returns_primary(tmp_path):
    """A primary role in the failover configuration is reported as primary."""
    path = _env_file(tmp_path, 'TOPSAILAI_WEIXIN_FAILOVER_ROLE="primary"\n')
    assert host_identity.read_role(path) == "primary"


def test_read_role_returns_secondary(tmp_path):
    """A secondary role is reported as secondary."""
    path = _env_file(tmp_path, "TOPSAILAI_WEIXIN_FAILOVER_ROLE=secondary\n")
    assert host_identity.read_role(path) == "secondary"


def test_read_role_ignores_comments_and_other_keys(tmp_path):
    """Only the role key is read; comments and other keys are skipped."""
    body = (
        "# TOPSAILAI_WEIXIN_FAILOVER_ROLE=secondary\n"
        f"TOPSAILAI_WEIXIN_FAILOVER_SECRET={SECRET_VALUE}\n"
        'TOPSAILAI_WEIXIN_FAILOVER_ROLE="primary"\n'
    )
    path = _env_file(tmp_path, body)
    assert host_identity.read_role(path) == "primary"


def test_read_role_missing_file_is_not_reported(tmp_path):
    """A missing file is not evidence of primary, so it reports nothing."""
    assert host_identity.read_role(str(tmp_path / "absent.env")) == ""


def test_read_role_unknown_value_is_not_reported(tmp_path):
    """An unknown role value is not echoed as if it were an answer."""
    path = _env_file(tmp_path, "TOPSAILAI_WEIXIN_FAILOVER_ROLE=standby\n")
    assert host_identity.read_role(path) == ""


def test_read_role_never_returns_the_secret(tmp_path):
    """The shared secret in the same file must never be returned."""
    body = (
        f"TOPSAILAI_WEIXIN_FAILOVER_SECRET={SECRET_VALUE}\n"
        'TOPSAILAI_WEIXIN_FAILOVER_ROLE="primary"\n'
    )
    path = _env_file(tmp_path, body)
    role = host_identity.read_role(path)
    assert role == "primary"
    assert SECRET_VALUE not in role


def test_read_role_empty_path_is_not_reported():
    """An unconfigured path reports nothing instead of raising."""
    assert host_identity.read_role("") == ""


def test_primary_address_returns_an_ipv4_address():
    """The default-route probe returns an IPv4 address or nothing."""
    address = host_identity.primary_address()
    assert address == "" or _is_ipv4(address)


def _is_ipv4(value: str) -> bool:
    """Report whether a string is a dotted-quad IPv4 address.

    Args:
        value (str): The candidate address.

    Returns:
        bool: True when the value has four numeric octets.
    """
    parts = value.split(".")
    if len(parts) != 4:
        return False
    return all(part.isdigit() and 0 <= int(part) <= 255 for part in parts)


def test_primary_address_reports_nothing_without_a_route(monkeypatch):
    """A host with no route reports nothing instead of raising."""

    class BrokenSocket:
        """Stand-in socket whose connect always fails."""

        def connect(self, _address):
            raise OSError("no route")

        def close(self):
            return None

    monkeypatch.setattr(socket, "socket", lambda *a, **k: BrokenSocket())
    assert host_identity.primary_address() == ""


def test_host_facts_names_the_four_fields(tmp_path):
    """The facts mapping carries hostname, address, os and role."""
    path = _env_file(tmp_path, 'TOPSAILAI_WEIXIN_FAILOVER_ROLE="secondary"\n')
    facts = host_identity.host_facts(path)
    assert set(facts) == {"hostname", "address", "os", "role"}
    assert facts["role"] == "secondary"
    assert facts["hostname"]


def test_render_who_is_four_short_lines():
    """The reply is four lines, one fact per line, readable on a phone."""
    text = host_identity.render_who(
        {
            "hostname": "host-a",
            "address": "10.0.0.5",
            "os": "Linux 6.1",
            "role": "primary",
        }
    )
    lines = text.split("\n")
    assert lines == [
        "host: host-a",
        "ip: 10.0.0.5",
        "os: Linux 6.1",
        "role: primary",
    ]


def test_render_who_names_a_missing_role_as_not_reported():
    """A missing role is named as not reported, never rendered as primary."""
    text = host_identity.render_who(
        {"hostname": "host-a", "address": "", "os": "", "role": ""}
    )
    assert "role: not reported" in text
    assert "primary" not in text
    assert "ip: not reported" in text


def test_control_who_is_registered_as_a_local_command():
    """Control test: fails when `/who` is removed from the registry."""
    spec = slash_commands.REGISTRY.get("who")
    assert spec is not None
    assert spec.kind == slash_commands.KIND_LOCAL
    assert spec.build_argv is None
    assert "/who" in slash_commands.help_text()


def test_control_host_identity_is_in_the_package_allowlist():
    """Control test: fails when the module is dropped from the package."""
    assert os.path.isfile(HOST_IDENTITY_PATH)
    with open(MAKEFILE_PATH, "r", encoding="utf-8") as handle:
        makefile = handle.read()
    assert "listener/host_identity.py" in makefile
