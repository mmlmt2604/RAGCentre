"""Local sessions end after an idle period and after an absolute lifetime, and say so."""

from __future__ import annotations

from pathlib import Path

import pytest

from users_support import Env, install_clock, open_env

IDLE, ABSOLUTE = 300, 1000


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    clock = install_clock(monkeypatch)
    with open_env(tmp_path, clock=clock, session_idle_seconds=IDLE, session_absolute_seconds=ABSOLUTE) as e:
        yield e


def test_a_session_idle_past_the_limit_is_told_it_ended(env: Env) -> None:
    env.advance(IDLE - 100)
    assert env.admin.get("/auth/me").status_code == 200
    env.advance(IDLE + 61)
    response = env.admin.get("/auth/me")
    assert response.status_code == 401
    error = response.json()["error"]
    assert error["code"] == "session_expired"
    assert error["message"] == "Your session ended. Sign in again."


def test_activity_keeps_a_session_alive_until_the_absolute_limit(env: Env) -> None:
    for _ in range(ABSOLUTE // 100 - 1):  # busy: a request every 100 seconds, far inside the idle limit
        env.advance(100)
        assert env.admin.get("/auth/me").status_code == 200
    env.advance(150)
    response = env.admin.get("/auth/me")
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "session_expired"


def test_an_unknown_token_stays_the_generic_unauthenticated_answer(env: Env) -> None:
    stranger = env.browser()
    stranger.client.cookies.set("ragcentre_session", "not-a-real-session-token")
    response = stranger.get("/auth/me")
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthorized"
    assert env.browser().get("/auth/me").json()["error"]["code"] == "unauthorized"


def test_last_seen_is_written_at_most_once_a_minute(env: Env) -> None:
    def last_seen() -> str:
        return str(env.ctx.db.scalar("SELECT last_seen_at FROM user_sessions"))

    first = last_seen()
    for _ in range(30):
        env.advance(1)
        assert env.admin.get("/auth/me").status_code == 200
    assert last_seen() == first, "30 requests inside one minute wrote the session row"
    env.advance(40)
    assert env.admin.get("/auth/me").status_code == 200
    second = last_seen()
    assert second > first
    for _ in range(10):
        env.advance(1)
        env.admin.get("/auth/me")
    assert last_seen() == second


def test_a_new_login_is_a_new_session_with_its_own_limits(env: Env) -> None:
    env.advance(IDLE + 10)
    assert env.admin.get("/auth/me").status_code == 401
    again = env.login("root")
    assert again.get("/auth/me").status_code == 200


def test_the_cookie_lives_as_long_as_the_absolute_limit(env: Env) -> None:
    response = env.browser().post("/auth/login", json={"username": "root", "password": "correct-horse-battery-staple"})
    assert f"Max-Age={ABSOLUTE}" in response.headers["set-cookie"]


def test_a_session_whose_user_was_disabled_behind_its_back_is_told_so(env: Env) -> None:
    env.ctx.db.execute("UPDATE users SET status = 'disabled'")
    response = env.admin.get("/auth/me")
    assert response.status_code == 401
    error = response.json()["error"]
    assert error["code"] == "user_disabled"
    assert error["message"] == "This account is disabled. Ask an administrator."
    # The login form never says so: a disabled user is a wrong password like any other.
    wrong = env.browser().post("/auth/login", json={"username": "root", "password": "correct-horse-battery-staple"})
    assert wrong.status_code == 401
    assert wrong.json()["error"]["code"] == "invalid_credentials"


def test_old_ended_sessions_are_dropped_when_someone_signs_in(env: Env) -> None:
    assert env.ctx.db.scalar("SELECT COUNT(*) FROM user_sessions") == 1
    env.advance(3 * 24 * 3600)
    env.login("root")
    assert env.ctx.db.scalar("SELECT COUNT(*) FROM user_sessions") == 1


def test_a_short_idle_limit_does_not_cut_off_a_busy_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = install_clock(monkeypatch)
    with open_env(tmp_path, clock=clock, session_idle_seconds=10) as env:
        for _ in range(12):  # a request every 4 seconds, inside the 10 second limit, past the one-minute touch interval
            env.advance(4)
            assert env.admin.get("/auth/me").status_code == 200
        env.advance(11)
        assert env.admin.get("/auth/me").json()["error"]["code"] == "session_expired"
