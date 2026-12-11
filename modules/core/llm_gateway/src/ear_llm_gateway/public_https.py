"""Account-selected, unapproved HTTPS destinations: resolve once, then dial only a checked IP."""

from __future__ import annotations

import asyncio
import socket
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network, ip_address

# Domain syntax is checked by the account profile parser before this policy. Never
# send an unapproved special-use name to the resolver (even if its answer is public).
_LOCAL_TLDS = frozenset(
    {
        "alt",
        "arpa",
        "corp",
        "example",
        "home",
        "internal",
        "invalid",
        "lan",
        "local",
        "localdomain",
        "localhost",
        "onion",
        "test",
    }
)
_V6_UNICAST = IPv6Network("2000::/3")
_V6_SPECIAL = (
    IPv6Network("2001::/23"),
    IPv6Network("2001:db8::/32"),
    IPv6Network("2002::/16"),
    IPv6Network("3fff::/20"),
)
_V4_SPECIAL = (IPv4Network("192.0.0.0/24"), IPv4Network("192.88.99.0/24"))


def public_name(host: str) -> bool:
    return host.rsplit(".", 1)[-1] not in _LOCAL_TLDS


def _public(address: IPv4Address | IPv6Address) -> bool:
    if not address.is_global or address.is_multicast or address.is_reserved:
        return False
    if isinstance(address, IPv4Address):
        return not any(address in subnet for subnet in _V4_SPECIAL)
    # Require native global unicast; don't accept scoped addresses, embedded IPv4,
    # translation/transition prefixes, documentation or special assignments.
    return (
        address.scope_id is None
        and address in _V6_UNICAST
        and not any(address in subnet for subnet in _V6_SPECIAL)
    )


async def resolve_public_ip(host: str, port: int) -> str:
    # The absolute DNS name suppresses resolver search domains. No answer or a
    # single disallowed answer rejects the *whole* set; never retry a hostname.
    answers = await asyncio.get_running_loop().getaddrinfo(
        host + ".", port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP
    )
    chosen = None
    for family, _, _, _, sockaddr in answers:
        address = ip_address(sockaddr[0])
        if (
            (family, address.version) not in ((socket.AF_INET, 4), (socket.AF_INET6, 6))
            or sockaddr[1] != port
            or (len(sockaddr) > 2 and sockaddr[3] != 0)
            or not _public(address)
        ):
            raise ValueError("invalid_public_model_destination")
        if chosen is None:
            chosen = str(address)
    if chosen is None:
        raise ValueError("invalid_public_model_destination")
    return chosen
