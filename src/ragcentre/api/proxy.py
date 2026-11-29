"""Believe ``X-Forwarded-For`` and ``X-Forwarded-Proto`` only from proxies the operator listed.

Every other peer is the client, whatever headers it sends. The server itself is started without uvicorn's
own proxy handling so there is one list of trusted proxies (``RAGCENTRE_TRUSTED_PROXIES``) and it defaults
to empty. Behind a listed proxy the client address (for sign-in throttling) and the request scheme (for the
cookie's ``Secure`` flag and the CSRF origin check) are the ones the proxy reports.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Sequence

from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


def parse_networks(entries: Sequence[str]) -> tuple[IPNetwork, ...]:
    return tuple(ipaddress.ip_network(entry, strict=False) for entry in entries)


def _address(text: str) -> IPAddress | None:
    try:
        return ipaddress.ip_address(text.strip())
    except ValueError:
        return None


def forwarded_client(chain: Sequence[str], trusted: Sequence[IPNetwork]) -> str | None:
    """The client in an X-Forwarded-For chain: the nearest address, walking in from the proxy, that is not
    itself a trusted proxy. ``None`` when the chain is empty or holds something that is not an address (the
    peer is then the client, so a malformed header never picks one)."""
    addresses = [token for token in (part.strip() for line in chain for part in line.split(",")) if token]
    if not addresses:
        return None
    for token in reversed(addresses):
        parsed = _address(token)
        if parsed is None:
            return None
        if not any(parsed in network for network in trusted):
            return str(parsed)
    return str(_address(addresses[0]))


class TrustedProxies:
    def __init__(self, app: ASGIApp, entries: Sequence[str]) -> None:
        self.app = app
        self.networks = parse_networks(entries)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in ("http", "websocket") and self.networks and scope.get("client"):
            peer = _address(scope["client"][0])
            if peer is not None and any(peer in network for network in self.networks):
                headers = Headers(scope=scope)
                scope = dict(scope)
                client = forwarded_client(headers.getlist("x-forwarded-for"), self.networks)
                if client is not None:
                    scope["client"] = (client, 0)
                proto = ",".join(headers.getlist("x-forwarded-proto")).split(",")[-1].strip().lower()
                if proto in ("http", "https"):
                    scope["scheme"] = proto if scope["type"] == "http" else {"http": "ws", "https": "wss"}[proto]
        await self.app(scope, receive, send)
