"""HTTP egress checks the address actually connected to, and never follows a redirect."""

from __future__ import annotations

import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx
import pytest

from ragcentre.errors import ValidationFailed
from ragcentre.providers.egress import checked_http_client, validate_destination

BLOCKED = [
    "127.0.0.1",
    "10.1.2.3",
    "172.16.0.1",
    "192.168.0.1",
    "100.64.0.1",
    "100.127.255.254",
    "169.254.169.254",
    "100.100.100.200",
    "168.63.129.16",
    "::1",
    "fc00::1",
    "fe80::1",
    "::ffff:127.0.0.1",
]


@pytest.mark.parametrize("address", BLOCKED)
@pytest.mark.parametrize("literal", [False, True], ids=["dns", "literal"])
def test_literal_and_dns_destinations_are_blocked(address: str, literal: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a, **kw: [
            (socket.AF_INET6 if ":" in address else socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 80))
        ],
    )
    host = f"[{address}]" if ":" in address else address
    url = f"http://{host}" if literal else "http://provider.test"
    with pytest.raises(ValidationFailed, match="Ask a platform administrator"):
        validate_destination({"base_url": url}, ())
    with checked_http_client() as client, pytest.raises(httpx.ConnectError, match="blocked"):
        client.get(url, timeout=0.1)


def test_dns_rebinding_is_checked_on_the_real_adapter_connect(ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    from dataclasses import replace

    from ragcentre.context import default_http_client_factory

    addresses = iter(["8.8.8.8", "8.8.8.8", "127.0.0.1"])
    seen = []

    def resolve(*args: Any, **kwargs: Any):
        address = next(addresses)
        seen.append(address)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 80))]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    ctx.http_client_factory = default_http_client_factory
    ctx.settings = replace(ctx.settings, max_attempts=1)
    provider = ctx.providers.create(
        "rebound", "embedder", "openai_compatible", {"base_url": "http://provider.test", "model": "m"}
    )
    result = ctx.providers.test(provider.id)
    assert not result["ok"] and result["outcome"] == "unreachable"
    assert seen == ["8.8.8.8", "8.8.8.8", "127.0.0.1"]


def test_redirect_is_returned_without_connecting_to_its_target(monkeypatch: pytest.MonkeyPatch) -> None:
    hits = []

    class Redirect(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/secret")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    original = socket.getaddrinfo

    def resolve(host, port, *args, **kwargs):
        return original("127.0.0.1" if host == "public.test" else host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    try:
        with checked_http_client(("public.test",), follow_redirects=True) as client:
            response = client.get(f"http://public.test:{server.server_port}/start")
            assert response.status_code == 302
        assert hits == ["/start"]
    finally:
        server.shutdown()
        server.server_close()
        worker.join()


def test_allowlist_exceptions_do_not_override_metadata_denial(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        socket, "getaddrinfo", lambda *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 80))]
    )
    validate_destination({"base_url": "http://internal.test"}, ("internal.test",))
    monkeypatch.setattr(
        socket, "getaddrinfo", lambda *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 80))]
    )
    with pytest.raises(ValidationFailed):
        validate_destination({"base_url": "http://internal.test"}, ("internal.test", "0.0.0.0/0"))
