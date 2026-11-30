"""A small OpenID Connect provider for tests and live checks: discovery, JWKS, authorization and token endpoints.

It signs ID tokens with RS256 using a key generated at start-up. The authorization endpoint approves at once as
whichever person ``set_user`` last named, then redirects back with a code; the token endpoint checks the code is
unused, the redirect URI is exactly the one the authorization request carried, and the PKCE verifier matches.
``tamper_next`` and the ``override`` fields let a test produce the tokens a hostile or broken provider would.

Run it by hand with ``python -m ragcentre.testing.mock_idp --port 5556 --client-id ragcentre``; a running one is
steered over ``POST /_test/user`` (a JSON claims object) and ``POST /_test/tamper``.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

from joserfc import jwt
from joserfc.jwk import RSAKey


class MockIdp:
    def __init__(self, *, client_id: str = "ragcentre", client_secret: str | None = None, port: int = 0) -> None:
        self.client_id = client_id
        self.client_secret = client_secret
        self.key = RSAKey.generate_key(2048, parameters={"kid": "mock-1", "use": "sig", "alg": "RS256"})
        self.user: dict[str, Any] = {"sub": "user-1", "preferred_username": "user-one", "name": "User One"}
        self.override: dict[str, Any] = {}
        self.lifetime = 300
        self.tamper = False
        self.codes: dict[str, dict[str, Any]] = {}
        self.requests: list[tuple[str, str]] = []
        self.authorizations: list[dict[str, str]] = []
        self.token_forms: list[dict[str, str]] = []
        self._server = ThreadingHTTPServer(("127.0.0.1", port), self._handler())
        self.port = self._server.server_address[1]
        self.issuer = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    # ---- control ---------------------------------------------------------------------------------

    def start(self) -> MockIdp:
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def __enter__(self) -> MockIdp:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()

    def set_user(self, **claims: Any) -> None:
        self.user = claims

    def id_token(self, *, nonce: str | None, audience: str | None = None) -> str:
        now = int(time.time())
        claims: dict[str, Any] = {
            "iss": self.issuer,
            "aud": audience or self.client_id,
            "iat": now,
            "exp": now + self.lifetime,
            **self.user,
        }
        if nonce is not None:
            claims["nonce"] = nonce
        claims.update(self.override)
        claims = {k: v for k, v in claims.items() if v is not None}
        token = jwt.encode({"alg": "RS256", "kid": "mock-1"}, claims, self.key)
        if self.tamper:
            self.tamper = False
            head, body, sig = token.split(".")
            flipped = bytearray(base64.urlsafe_b64decode(sig + "=" * (-len(sig) % 4)))
            flipped[0] ^= 0xFF
            token = f"{head}.{body}.{base64.urlsafe_b64encode(bytes(flipped)).rstrip(b'=').decode()}"
        return token

    # ---- the server ------------------------------------------------------------------------------

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        idp = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                return

            def _send(self, status: int, body: Any = None, headers: dict[str, str] | None = None) -> None:
                payload = json.dumps(body).encode() if body is not None else b""
                self.send_response(status)
                for name, value in (headers or {}).items():
                    self.send_header(name, value)
                if body is not None:
                    self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def _read(self) -> bytes:
                return self.rfile.read(int(self.headers.get("Content-Length") or 0))

            def do_GET(self) -> None:
                parts = urlsplit(self.path)
                idp.requests.append(("GET", parts.path))
                if parts.path == "/.well-known/openid-configuration":
                    self._send(
                        200,
                        {
                            "issuer": idp.issuer,
                            "authorization_endpoint": f"{idp.issuer}/authorize",
                            "token_endpoint": f"{idp.issuer}/token",
                            "jwks_uri": f"{idp.issuer}/jwks",
                            "id_token_signing_alg_values_supported": ["RS256"],
                            "code_challenge_methods_supported": ["S256"],
                        },
                    )
                elif parts.path == "/jwks":
                    self._send(200, {"keys": [idp.key.as_dict(private=False)]})
                elif parts.path == "/authorize":
                    query = {k: v[0] for k, v in parse_qs(parts.query).items()}
                    idp.authorizations.append(query)
                    redirect = query.get("redirect_uri", "")
                    if query.get("client_id") != idp.client_id or not redirect:
                        self._send(400, {"error": "invalid_request"})
                        return
                    code = secrets.token_urlsafe(16)
                    idp.codes[code] = {
                        "redirect_uri": redirect,
                        "nonce": query.get("nonce"),
                        "challenge": query.get("code_challenge"),
                        "used": False,
                    }
                    target = f"{redirect}?{urlencode({'code': code, 'state': query.get('state', '')})}"
                    self._send(302, None, {"Location": target})
                else:
                    self._send(404, {"error": "not_found"})

            def do_POST(self) -> None:
                parts = urlsplit(self.path)
                idp.requests.append(("POST", parts.path))
                raw = self._read()
                if parts.path == "/_test/user":
                    idp.user = json.loads(raw)
                    self._send(204)
                elif parts.path == "/_test/tamper":
                    idp.tamper = True
                    self._send(204)
                elif parts.path == "/_test/override":
                    idp.override = json.loads(raw)
                    self._send(204)
                elif parts.path == "/token":
                    form = {k: v[0] for k, v in parse_qs(raw.decode()).items()}
                    idp.token_forms.append(form)
                    entry = idp.codes.get(form.get("code", ""))
                    verifier = form.get("code_verifier", "")
                    challenge = (
                        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
                    )
                    ok = (
                        entry is not None
                        and not entry["used"]
                        and form.get("grant_type") == "authorization_code"
                        and form.get("redirect_uri") == entry["redirect_uri"]
                        and entry["challenge"] == challenge
                        and form.get("client_id") == idp.client_id
                        and (idp.client_secret is None or form.get("client_secret") == idp.client_secret)
                    )
                    if not ok or entry is None:
                        self._send(400, {"error": "invalid_grant"})
                        return
                    entry["used"] = True
                    self._send(
                        200,
                        {
                            "access_token": secrets.token_urlsafe(16),
                            "token_type": "Bearer",
                            "id_token": idp.id_token(nonce=entry["nonce"]),
                        },
                    )
                else:
                    self._send(404, {"error": "not_found"})

        return Handler


def main() -> None:
    parser = argparse.ArgumentParser(description="A mock OpenID Connect provider for local checks.")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--client-id", default="ragcentre")
    parser.add_argument("--client-secret", default=None)
    args = parser.parse_args()
    idp = MockIdp(client_id=args.client_id, client_secret=args.client_secret, port=args.port).start()
    print(json.dumps({"issuer": idp.issuer, "port": idp.port}), flush=True)
    threading.Event().wait()


if __name__ == "__main__":
    main()
