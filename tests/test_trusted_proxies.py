"""The client address and scheme come from a proxy only when the operator listed that proxy."""

from __future__ import annotations

from pathlib import Path

import pytest

from ragcentre.api.proxy import forwarded_client, parse_networks
from users_support import PASSWORD, Env, open_env

PROXY = ("10.0.0.1", 4000)
WRONG = "definitely-the-wrong-password"


def test_the_client_is_the_nearest_address_that_is_not_a_trusted_proxy() -> None:
    trusted = parse_networks(["10.0.0.0/8"])
    assert forwarded_client(["203.0.113.5"], trusted) == "203.0.113.5"
    # A client can prepend what it likes; only what trusted proxies appended counts.
    assert forwarded_client(["1.2.3.4, 203.0.113.5, 10.1.1.1"], trusted) == "203.0.113.5"
    assert forwarded_client(["203.0.113.5", "10.2.2.2"], trusted) == "203.0.113.5"
    assert forwarded_client(["10.3.3.3, 10.4.4.4"], trusted) == "10.3.3.3"


@pytest.mark.parametrize("chain", [[], [""], ["not-an-address"], ["203.0.113.5, garbage"], ["203.0.113.5:80"]])
def test_a_malformed_chain_picks_no_one(chain: list[str]) -> None:
    assert forwarded_client(chain, parse_networks(["10.0.0.1"])) is None


def failures(env: Env, kind: str = "name") -> dict[str, int]:
    """Failure counts the throttle holds, by client address."""
    return {key[-1]: count for key, (count, _) in env.ctx.login_throttle._failures.items() if key[0] == kind}


def wrong_login(env: Env, peer: tuple[str, int], **headers: str) -> None:
    caller = env.browser(client=peer)
    response = caller.post("/auth/login", json={"username": "root", "password": WRONG}, headers=headers)
    assert response.status_code == 401


def test_nothing_is_trusted_by_default(tmp_path: Path) -> None:
    with open_env(tmp_path) as env:
        wrong_login(env, ("203.0.113.9", 1), **{"X-Forwarded-For": "1.1.1.1"})
        wrong_login(env, ("203.0.113.9", 2), **{"X-Forwarded-For": "2.2.2.2"})
        assert failures(env) == {"203.0.113.9": 2}


def test_a_peer_that_is_not_listed_cannot_pick_its_own_address(tmp_path: Path) -> None:
    with open_env(tmp_path, trusted_proxies=("10.0.0.1",)) as env:
        wrong_login(env, ("203.0.113.9", 1), **{"X-Forwarded-For": "1.1.1.1"})
        assert failures(env) == {"203.0.113.9": 1}


def test_behind_a_listed_proxy_each_forwarded_client_has_its_own_failures(tmp_path: Path) -> None:
    with open_env(tmp_path, trusted_proxies=("10.0.0.1",)) as env:
        for _ in range(3):
            wrong_login(env, PROXY, **{"X-Forwarded-For": "198.51.100.1"})
        wrong_login(env, PROXY, **{"X-Forwarded-For": "198.51.100.2"})
        assert failures(env) == {"198.51.100.1": 3, "198.51.100.2": 1}


def test_a_client_cannot_launder_itself_through_a_header_it_prepends(tmp_path: Path) -> None:
    with open_env(tmp_path, trusted_proxies=("10.0.0.1",)) as env:
        # The proxy appends the real peer, so a different leading value changes nothing.
        wrong_login(env, PROXY, **{"X-Forwarded-For": "9.9.9.1, 198.51.100.1"})
        wrong_login(env, PROXY, **{"X-Forwarded-For": "9.9.9.2, 198.51.100.1"})
        assert failures(env) == {"198.51.100.1": 2}


def test_the_proxy_without_a_header_is_the_client(tmp_path: Path) -> None:
    with open_env(tmp_path, trusted_proxies=("10.0.0.0/24",)) as env:
        wrong_login(env, PROXY)
        assert failures(env) == {"10.0.0.1": 1}


# ---- the session cookie's Secure flag ---------------------------------------------------------


def cookie_after_login(env: Env, **kwargs: object) -> str:
    response = env.browser(**kwargs).post("/auth/login", json={"username": "root", "password": PASSWORD})  # type: ignore[arg-type]
    assert response.status_code == 200
    return str(response.headers["set-cookie"]).lower()


def test_plain_http_gets_a_cookie_without_secure(tmp_path: Path) -> None:
    with open_env(tmp_path) as env:
        assert "secure" not in cookie_after_login(env, base_url="http://testserver")


def test_https_gets_a_secure_cookie(tmp_path: Path) -> None:
    with open_env(tmp_path) as env:
        assert "; secure" in cookie_after_login(env, base_url="https://testserver")


def test_the_setting_makes_the_cookie_secure_behind_a_tls_terminating_proxy(tmp_path: Path) -> None:
    with open_env(tmp_path, cookie_secure=True) as env:
        assert "; secure" in cookie_after_login(env, base_url="http://testserver")


def test_a_listed_proxy_that_reports_https_makes_the_cookie_secure(tmp_path: Path) -> None:
    with open_env(tmp_path, trusted_proxies=("10.0.0.1",)) as env:
        caller = env.browser(client=PROXY)
        response = caller.post(
            "/auth/login",
            json={"username": "root", "password": PASSWORD},
            headers={"X-Forwarded-Proto": "https", "Origin": "https://testserver"},
        )
        assert "; secure" in response.headers["set-cookie"].lower()


def test_an_unlisted_peer_cannot_claim_https(tmp_path: Path) -> None:
    with open_env(tmp_path, trusted_proxies=("10.0.0.1",)) as env:
        caller = env.browser(client=("203.0.113.9", 1))
        response = caller.post(
            "/auth/login", json={"username": "root", "password": PASSWORD}, headers={"X-Forwarded-Proto": "https"}
        )
        assert "secure" not in response.headers["set-cookie"].lower()
