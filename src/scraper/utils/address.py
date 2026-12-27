"""Telling a public address from one on this machine or its network.

A scraper fetches addresses that somebody else wrote: a link on a page, the target of
a redirect, a URL a user of the calling application typed in. Run on a server, any of
those can name the server itself, a neighbour on its network or a cloud metadata
endpoint, and the reply comes back as though a website had served it.

Checking the name is not enough, because a name can resolve to a public address when it
is checked and a private one when it is connected to. So :func:`require_public` hands
back the addresses it approved, and the transport connects to exactly those.
"""

from __future__ import annotations

import ipaddress
import socket
from typing import List, Union
from urllib.parse import urlsplit

from ..exceptions import NotPublic

_NAT64 = ipaddress.ip_network("64:ff9b::/96")

_LOCAL_NAMES = ("localhost", "localhost.localdomain")
_LOCAL_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home.arpa")
"""Names that mean this machine or its network wherever they are resolved.

Only consulted when the name cannot be resolved here, because a proxy will do it. A
proxy on this machine resolves ``localhost`` to itself.
"""

_Address = Union[ipaddress.IPv4Address, ipaddress.IPv6Address]


def _embedded(address: _Address) -> _Address:
    """The IPv4 address an IPv6 one stands for, when it stands for one.

    Each of these forms reaches the IPv4 address inside it, and the IPv6 spelling reads
    as global. Left alone, ``::ffff:127.0.0.1`` is a public address.
    """
    if isinstance(address, ipaddress.IPv4Address):
        return address
    if address.ipv4_mapped is not None:
        return address.ipv4_mapped
    if address.sixtofour is not None:
        return address.sixtofour
    if address.teredo is not None:
        return address.teredo[1]
    if address in _NAT64:
        return ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
    return address


def is_public(address: str) -> bool:
    """Whether *address*, an IP literal, is one on the public internet."""
    try:
        parsed = ipaddress.ip_address(address.split("%")[0].strip("[]"))
    except ValueError:
        return False
    return _embedded(parsed).is_global


def require_public(url: str, *, resolve: bool = True) -> List[str]:
    """The addresses *url*'s host may be reached at, or :class:`NotPublic`.

    Every address the name has must be public, not just one of them: the client picks
    which to connect to, and a name with one private record among public ones would be
    let through and then connected to on the private one.

    Args:
        resolve: Look the name up here. ``False`` when a proxy will do it, where a
            lookup made here would say nothing about the answer the proxy gets. Then
            only an IP literal and a name that is local everywhere are refused, and the
            list comes back empty.
    """
    parts = urlsplit(url)
    host = (parts.hostname or "").rstrip(".").lower()
    if not host:
        raise NotPublic(url)

    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if not _embedded(literal).is_global:
            raise NotPublic(url, host)
        return [host]

    if host in _LOCAL_NAMES or host.endswith(_LOCAL_SUFFIXES):
        raise NotPublic(url, host)
    if not resolve:
        # `2130706433`, `0x7f.1` and `127.1` are all 127.0.0.1 to whatever connects,
        # and none of them is an address as far as `ipaddress` is concerned.
        try:
            legacy = socket.inet_ntoa(socket.inet_aton(host))
        except (OSError, ValueError):
            return []
        if not is_public(legacy):
            raise NotPublic(url, legacy)
        return []

    try:
        port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
    except ValueError:
        raise NotPublic(url) from None
    # An OSError here is a name that does not resolve. It is left to propagate, so it
    # reads as the connection failure it is and not as a refusal.
    found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addresses: List[str] = []
    for entry in found:
        address = str(entry[4][0]).split("%")[0]
        if not is_public(address):
            raise NotPublic(url, address)
        if address not in addresses:
            addresses.append(address)
    if not addresses:
        raise NotPublic(url)
    return addresses
