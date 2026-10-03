# bridge/binds.py — which interface each bridge listener binds
"""
The bridge has two listeners: the u2u listener (``grove_host``) and the Matrix
appservice HTTP server (``as_host``). Neither ever listens on every interface
by default. Each binds a host named in config, and the default is loopback.

A wildcard bind (``0.0.0.0`` / ``::``) is refused at startup, naming the key,
unless ``allow_all_interfaces`` is set explicitly. That flag logs a WARNING on
every start. LAN use (u2u) or a Synapse on another host (appservice) needs an
explicit interface address, not a wildcard (one-box D8; the interface itself
is the operator's choice and is not decided here).
"""

import ipaddress
import logging

log = logging.getLogger("bridge.binds")

DEFAULT_HOST = "127.0.0.1"


class BindRefused(ValueError):
    """A listener host was refused at startup. The message names the config key."""


def is_wildcard(host: str) -> bool:
    text = host.strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    try:
        return ipaddress.ip_address(text).is_unspecified
    except ValueError:
        return False


def resolve_bind_host(key: str, host: str | None, allow_all_interfaces: bool) -> str:
    """Return the host to bind for config ``key``, or raise ``BindRefused``."""
    value = DEFAULT_HOST if host is None else host.strip()
    if not value:
        raise BindRefused(
            f"{key} is empty; name an interface address (default {DEFAULT_HOST})"
        )
    if is_wildcard(value):
        if not allow_all_interfaces:
            raise BindRefused(
                f"{key}={value!r} would listen on every interface and is refused. "
                f"Set {key} to one explicit interface address (default "
                f"{DEFAULT_HOST}), or set allow_all_interfaces: true to accept "
                f"a wildcard bind."
            )
        log.warning(
            "allow_all_interfaces is set: %s=%s listens on EVERY interface",
            key,
            value,
        )
    return value
