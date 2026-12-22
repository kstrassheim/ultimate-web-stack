"""Loopback-only access checks.

The dev deployment of this stack is reachable from the public internet
(``https://ultimate-web-stack-dev.azurewebsites.net``). The development-only
mock authentication scheme must therefore never serve a remote caller: it
accepts mock identities without ever talking to Entra (issue #162).

These helpers answer a single question: did this request arrive from the
machine the backend itself runs on? They are used by the mock auth scheme
(HTTP) and by the WebSocket handshake, which authenticates out of band.
"""

import ipaddress

# Host names that always mean "this machine".
_LOCAL_HOSTNAMES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
    }
)


def is_loopback_host(host) -> bool:
    """Return ``True`` when ``host`` addresses the local machine.

    Accepts IPv4 (``127.0.0.0/8``), IPv6 (``::1``), IPv4-mapped IPv6
    (``::ffff:127.0.0.1``) and the usual local host names. Anything else -
    including a public address, a private LAN address, or a reverse-proxy
    address - is not local.
    """
    if not host:
        return False

    candidate = str(host).strip()
    # "[::1]" -> "::1"
    if candidate.startswith("[") and "]" in candidate:
        candidate = candidate[1 : candidate.index("]")]
    # "::1%eth0" -> "::1"
    if "%" in candidate:
        candidate = candidate.split("%", 1)[0]

    if candidate.lower() in _LOCAL_HOSTNAMES:
        return True

    try:
        address = ipaddress.ip_address(candidate)
    except ValueError:
        return False

    # An IPv4-mapped IPv6 address (::ffff:127.0.0.1) is a loopback address
    # whenever the address it carries is one.
    mapped = getattr(address, "ipv4_mapped", None)
    if mapped is not None:
        return mapped.is_loopback

    return address.is_loopback


def client_host(client) -> str | None:
    """Extract the peer host from an ASGI ``(host, port)`` client tuple."""
    if client is None:
        return None
    try:
        return client[0]
    except (TypeError, IndexError, KeyError):
        return None
