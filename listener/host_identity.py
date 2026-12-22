'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-12-22
Purpose: Answer `/who`: which machine this bridge runs on and which role it holds.

The role is not a concept this project owns. The failover component decides
which host serves WeChat, and it already names the two roles `primary` and
`secondary` in its own operator configuration. Reusing that one source keeps a
single answer to "which role is this host", instead of a second spelling that
could disagree with the coordinator.

Only the role key is read. The same file carries the shared secret, so the file
is streamed line by line and every other line is discarded unread: the secret
never enters this process's memory, a log line, or a reply.

A value the source did not report is named as not reported. A missing file is
not evidence of the primary role, so it never renders as one.
'''

import os
import platform
import socket

from chat_format import NOT_REPORTED

# The role key the failover component reads from its own configuration. The
# name is the failover project's, not a second spelling invented here.
ROLE_KEY = "TOPSAILAI_WEIXIN_FAILOVER_ROLE"

# The two roles the failover component defines. Any other value is treated as
# not reported rather than echoed, because an unknown role is not an answer.
KNOWN_ROLES = ("primary", "secondary")

# A routable address used only to ask the kernel which source address it would
# pick. A UDP connect sends no packet, so this costs nothing and needs no peer.
ROUTE_PROBE_ADDRESS = ("192.0.2.1", 9)


def read_role(env_path: str) -> str:
    """Read the failover role from the failover component's env file.

    The file is streamed line by line and only the role line is kept, because
    the same file holds the shared secret. Reading the whole file would pull
    that secret into memory for no reason.

    Args:
        env_path (str): Absolute path of the failover env file.

    Returns:
        str: `primary`, `secondary`, or an empty string when the file is
            missing, unreadable, or does not name a known role.
    """
    if not env_path:
        return ""
    try:
        with open(env_path, "r", encoding="utf-8") as handle:
            for line in handle:
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                key, separator, value = stripped.partition("=")
                if not separator or key.strip() != ROLE_KEY:
                    continue
                role = value.strip().strip("\"'").strip().lower()
                return role if role in KNOWN_ROLES else ""
    except OSError:
        return ""
    return ""


def primary_address() -> str:
    """Return the IPv4 address the default route would use.

    A host can carry many addresses, and the first non-loopback one is often a
    container bridge that no peer can reach. Asking the kernel which source
    address it would choose for an off-host destination names the address that
    actually carries traffic.

    Returns:
        str: The IPv4 address, or an empty string when no route exists.
    """
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(ROUTE_PROBE_ADDRESS)
        return probe.getsockname()[0]
    except OSError:
        return ""
    finally:
        probe.close()


def host_facts(env_path: str) -> dict:
    """Collect the machine facts `/who` reports.

    Args:
        env_path (str): Absolute path of the failover env file.

    Returns:
        dict: `hostname`, `address`, `os`, and `role`, each a string that is
            empty when the source did not report it.
    """
    return {
        "hostname": socket.gethostname(),
        "address": primary_address(),
        "os": f"{platform.system()} {platform.release()}".strip(),
        "role": read_role(env_path),
    }


def render_who(facts: dict) -> str:
    """Render the machine facts as a short plain-text reply.

    Four lines, one fact per line: WeChat renders a proportional font, so a
    table would not line up and a paragraph would not be read.

    Args:
        facts (dict): The mapping returned by `host_facts`.

    Returns:
        str: The `/who` reply text.
    """
    lines = [
        f"host: {facts.get('hostname') or NOT_REPORTED}",
        f"ip: {facts.get('address') or NOT_REPORTED}",
        f"os: {facts.get('os') or NOT_REPORTED}",
        f"role: {facts.get('role') or NOT_REPORTED}",
    ]
    return "\n".join(lines)
