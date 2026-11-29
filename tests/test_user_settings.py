"""Settings that govern local sessions, setup links, trusted proxies and the cookie."""

from __future__ import annotations

import pytest

from ragcentre.settings import Settings


def test_defaults_match_the_documented_lifetimes() -> None:
    s = Settings.from_env({})
    assert s.session_idle_seconds == 8 * 3600
    assert s.session_absolute_seconds == 7 * 24 * 3600
    assert s.setup_link_hours == 72
    assert s.trusted_proxies == ()
    assert s.cookie_secure is False


def test_environment_overrides() -> None:
    s = Settings.from_env(
        {
            "RAGCENTRE_SESSION_IDLE_SECONDS": "30",
            "RAGCENTRE_SESSION_ABSOLUTE_SECONDS": "600",
            "RAGCENTRE_SETUP_LINK_HOURS": "1",
            "RAGCENTRE_TRUSTED_PROXIES": "10.0.0.1, 192.168.0.0/16",
            "RAGCENTRE_COOKIE_SECURE": "True",
        }
    )
    assert (s.session_idle_seconds, s.session_absolute_seconds, s.setup_link_hours) == (30, 600, 1)
    assert s.trusted_proxies == ("10.0.0.1", "192.168.0.0/16")
    assert s.cookie_secure is True


@pytest.mark.parametrize("name", ["RAGCENTRE_SESSION_IDLE_SECONDS", "RAGCENTRE_SESSION_ABSOLUTE_SECONDS"])
def test_a_lifetime_must_be_positive(name: str) -> None:
    with pytest.raises(ValueError, match="at least 1"):
        Settings.from_env({name: "0"})


def test_a_trusted_proxy_must_be_an_address_or_network() -> None:
    with pytest.raises(ValueError, match="not an IP address or network"):
        Settings.from_env({"RAGCENTRE_TRUSTED_PROXIES": "proxy.example.com"})
