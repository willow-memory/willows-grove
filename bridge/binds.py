# bridge/binds.py — which interface each bridge listener binds
"""
The bridge has two listeners: the u2u listener (``grove_host``) and the Matrix
appservice HTTP server (``as_host``). Neither ever listens on every interface
by default. Each binds a host named in config, and the default is loopback.

A wildcard bind is refused at startup, naming the key, unless
``allow_all_interfaces`` is set explicitly. That flag logs a WARNING on every
start. LAN use (u2u) or a Synapse on another host (appservice) needs an
explicit interface address, not a wildcard (one-box D8; the interface itself
is the operator's choice and is not decided here).

"Wildcard" is decided by what the bind would do, not by how it is spelled. Both
listeners hand the host to ``loop.create_server`` (``asyncio.start_server`` for
u2u, ``aiohttp.web.TCPSite`` for the appservice), which resolves it with
``getaddrinfo(host, port, family=AF_UNSPEC, type=SOCK_STREAM,
flags=AI_PASSIVE)`` and binds every result. This module resolves the same way
and refuses if any result is the unspecified address, so ``0``, ``0x0``,
``0.0``, ``000.0.0.0``, ``0x00000000`` and a hostname that resolves to a
wildcard are all caught. ``*`` and the empty string are refused outright (an
empty host also means "all interfaces" to asyncio).
"""

import ipaddress
import logging
import socket

log = logging.getLogger("bridge.binds")

DEFAULT_HOST = "127.0.0.1"


class BindRefused(ValueError):
    """A listener host was refused at startup. The message names the config key."""


def _strip_brackets(host: str) -> str:
    text = host.strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1].strip()
    return text


def _is_unspecified(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if ip.is_unspecified:
        return True
    mapped = getattr(ip, "ipv4_mapped", None)
    return mapped is not None and mapped.is_unspecified


def is_wildcard(host: str, port: int | None = None, key: str = "host") -> bool:
    """True if binding ``host`` would listen on an unspecified address.

    Resolves exactly as the listeners' bind does. Raises ``BindRefused`` (naming
    ``key``) when the host is empty, ``*``, or does not resolve: a host that
    cannot be resolved cannot be proven not to be a wildcard.
    """
    text = _strip_brackets(host)
    if not text or text == "*":
        raise BindRefused(
            f"{key}={host!r} is not an interface address; name one "
            f"(default {DEFAULT_HOST})"
        )
    try:
        infos = socket.getaddrinfo(
            text, port, type=socket.SOCK_STREAM, flags=socket.AI_PASSIVE
        )
    except (OSError, UnicodeError) as exc:
        raise BindRefused(
            f"{key}={host!r} does not resolve ({exc}); cannot prove it is not "
            f"a wildcard, so it is refused"
        ) from exc
    if not infos:
        raise BindRefused(f"{key}={host!r} resolved to no addresses; refused")
    return any(_is_unspecified(info[4][0]) for info in infos)


def resolve_bind_host(
    key: str,
    host: str | None,
    allow_all_interfaces: bool,
    port: int | None = None,
) -> str:
    """Return the host to bind for config ``key``, or raise ``BindRefused``.

    Brackets (``[::]``) are stripped here, so the returned value is what the
    listener binds.
    """
    value = DEFAULT_HOST if host is None else _strip_brackets(host)
    if not value:
        raise BindRefused(
            f"{key} is empty; name an interface address (default {DEFAULT_HOST})"
        )
    if value == "*":
        raise BindRefused(
            f"{key}='*' is not an interface address and is refused; name one "
            f"(default {DEFAULT_HOST})"
        )
    if is_wildcard(value, port, key):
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
