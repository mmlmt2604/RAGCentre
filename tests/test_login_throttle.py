"""Sign-in throttling is a progressive delay, never a lockout, and the client is who the trusted proxy says."""

from __future__ import annotations

from pathlib import Path

import pytest

from ragcentre.accounts.throttle import LoginThrottle
from ragcentre.errors import RateLimited
from users_support import PASSWORD, Env, open_env

WRONG = "definitely-the-wrong-password"


class Fake:
    """A clock that only moves when told, and a sleep that records instead of waiting."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def make(fake: Fake, **kwargs: float) -> LoginThrottle:
    return LoginThrottle(clock=fake.clock, sleep=fake.sleep, **kwargs)  # type: ignore[arg-type]


def test_the_first_few_failures_cost_nothing_then_the_delay_doubles_up_to_a_cap() -> None:
    fake = Fake()
    t = make(fake, free_per_name=3, base_delay=1.0, max_delay=5.0)
    delays = []
    for _ in range(9):
        delays.append(t.delay_for("ana", "1.1.1.1"))
        t.failed("ana", "1.1.1.1")
    assert delays == [0, 0, 0, 0, 1, 2, 4, 5, 5]


def test_failures_from_one_client_do_not_slow_another() -> None:
    t = make(Fake())
    for _ in range(20):
        t.failed("ana", "1.1.1.1")
    assert t.delay_for("ana", "1.1.1.1") > 0
    assert t.delay_for("ana", "2.2.2.2") == 0
    assert t.delay_for("bob", "2.2.2.2") == 0


def test_a_whole_address_is_slowed_whoever_it_signs_in_as() -> None:
    t = make(Fake(), free_per_address=10)
    for i in range(12):
        t.failed(f"user{i}", "1.1.1.1")  # a spray across names: no single name is over its allowance
    assert t.delay_for("brand-new-name", "1.1.1.1") > 0
    assert t.delay_for("brand-new-name", "2.2.2.2") == 0


def test_a_correct_password_ends_the_failures_for_that_name_only() -> None:
    t = make(Fake())
    for _ in range(6):
        t.failed("ana", "1.1.1.1")
    t.succeeded("ana", "1.1.1.1")
    assert t.delay_for("ana", "1.1.1.1") == 0


def test_failures_are_forgotten_after_the_window() -> None:
    fake = Fake()
    t = make(fake, window=900)
    for _ in range(8):
        t.failed("ana", "1.1.1.1")
    assert t.delay_for("ana", "1.1.1.1") > 0
    fake.now += 901
    assert t.delay_for("ana", "1.1.1.1") == 0


def test_waiting_is_bounded_so_a_flood_cannot_pin_every_thread() -> None:
    fake = Fake()
    t = make(fake, max_waiting=1)
    for _ in range(8):
        t.failed("ana", "1.1.1.1")
    t._waiting = 1  # one attempt is already waiting
    with pytest.raises(RateLimited):
        t.wait("ana", "1.1.1.1")
    assert fake.slept == []
    t._waiting = 0
    t.wait("ana", "1.1.1.1")
    assert fake.slept and t._waiting == 0


def test_the_table_of_failures_has_a_ceiling() -> None:
    t = make(Fake(), max_entries=50)
    for i in range(500):
        t.failed(f"guess{i}", "1.1.1.1")
    assert len(t._failures) <= 50


# ---- through HTTP -----------------------------------------------------------------------------


@pytest.fixture
def env(tmp_path: Path) -> Env:
    with open_env(tmp_path) as e:
        e.fake = Fake()  # type: ignore[attr-defined]
        e.ctx.login_throttle.sleep = e.fake.sleep  # type: ignore[attr-defined]
        e.ctx.login_throttle.clock = e.fake.clock  # type: ignore[attr-defined]
        yield e


def attempt(env: Env, password: str, client: tuple[str, int], username: str = "root") -> int:
    caller = env.browser(client=client)
    return int(caller.post("/auth/login", json={"username": username, "password": password}).status_code)


def test_the_right_password_from_another_client_succeeds_after_five_wrong_guesses(env: Env) -> None:
    for _ in range(5):
        assert attempt(env, WRONG, ("203.0.113.9", 4000)) == 401
    waited = list(env.fake.slept)  # the prober's fifth guess waited; nobody else should
    assert attempt(env, PASSWORD, ("198.51.100.7", 4000)) == 200
    assert env.fake.slept == waited, "the real user was made to wait for someone else's guesses"


def test_the_same_client_waits_longer_each_time_and_still_gets_in_with_the_right_password(env: Env) -> None:
    prober = ("203.0.113.9", 4000)
    for _ in range(7):
        assert attempt(env, WRONG, prober) == 401
    assert env.fake.slept == [1.0, 2.0, 4.0]  # failures 4, 5 and 6 each waited before being looked at
    assert attempt(env, PASSWORD, prober) == 200  # never locked out, only made to wait
    assert env.fake.slept == [1.0, 2.0, 4.0, 5.0]  # 8 s would be next; the cap holds it at 5
    assert attempt(env, PASSWORD, prober) == 200  # the success cleared this name's failures
    assert env.fake.slept == [1.0, 2.0, 4.0, 5.0]


def test_an_unknown_name_is_throttled_exactly_like_a_real_one(env: Env) -> None:
    for _ in range(5):
        assert attempt(env, WRONG, ("203.0.113.9", 1), username="nobody-here") == 401
    assert env.fake.slept == [1.0]


def test_a_disabled_user_gets_the_same_generic_answer_on_the_form(env: Env) -> None:
    env.ctx.db.execute("UPDATE users SET status = 'disabled'")
    response = env.browser().post("/auth/login", json={"username": "root", "password": PASSWORD})
    assert response.status_code == 401
    assert response.json()["error"]["message"] == "Wrong username or password."


def test_access_log_lines_do_not_carry_a_setup_link_token() -> None:
    import logging

    from ragcentre.logs import HideSetupLinks

    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:5", "GET", "/v1/auth/setup-link/SECRETtoken_123?x=1", "1.1", 404), None,
    )  # fmt: skip
    assert HideSetupLinks().filter(record)
    text = record.getMessage()
    assert "SECRETtoken_123" not in text and "/v1/auth/setup-link/[REDACTED]?x=1" in text
    page = logging.LogRecord("x", logging.INFO, "", 0, "GET /join/ABCdef-_9 ok", None, None)
    HideSetupLinks().filter(page)
    assert page.getMessage() == "GET /join/[REDACTED] ok"
