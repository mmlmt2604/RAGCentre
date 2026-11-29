"""The audit log core: what a row may hold, the cap on denied rows, counters and retention."""

from __future__ import annotations

import logging

import pytest

from ragcentre import audit
from ragcentre.audit import Action, Actor, Outcome, Refused, Target, TargetType, UnknownAction
from ragcentre.context import AppContext
from ragcentre.hashing import new_id
from ragcentre.timeutil import after

CANARY = "Canary-Pa55word-do-not-store"


def _rows(ctx: AppContext) -> list[dict[str, object]]:
    return [dict(r) for r in ctx.db.all("SELECT * FROM audit_events ORDER BY id")]


def _route() -> Target:
    target = audit.route_target("GET", "/v1/corpora/{corpus_id}")
    assert target is not None
    return target


def test_a_row_holds_the_actor_team_action_target_and_outcome(ctx: AppContext) -> None:
    user, corpus = new_id(), new_id()
    assert audit.record(ctx, Actor.session(user), Action.CORPUS_UPDATE, team_id="team-main",
                        target=Target(TargetType.CORPUS, corpus))  # fmt: skip
    (row,) = _rows(ctx)
    assert (row["actor_kind"], row["actor_id"], row["team_id"], row["action"]) == (
        "session",
        user,
        "team-main",
        "corpus.update",
    )
    assert (row["target_type"], row["target_id"], row["outcome"]) == ("corpus", corpus, "ok")  # fmt: skip


def test_every_action_in_the_registry_has_a_spec_and_every_spec_an_action() -> None:
    assert set(audit.REGISTRY) == set(Action)
    for action in Action:
        assert audit.spec_for(action).default in audit.spec_for(action).outcomes


def test_the_registry_rejects_an_unknown_action(ctx: AppContext) -> None:
    with pytest.raises(UnknownAction):
        audit.spec_for("user.delete_everything")
    assert not audit.record(ctx, Actor.anonymous(), "user.delete_everything")  # type: ignore[arg-type]
    assert _rows(ctx) == []


@pytest.mark.parametrize(
    "bad",
    [CANARY, "p@ssw0rd", "x" * 43, "a" * 64, "SELECT 1", "../etc/passwd", "", "what is our refund policy?"],
)
def test_a_target_that_is_not_a_generated_id_is_refused(bad: str) -> None:
    for kind in TargetType:
        with pytest.raises(Refused) as caught:
            Target(kind, bad)
        assert not bad or bad not in str(caught.value)


def test_a_route_target_must_be_a_route_of_the_policy_table() -> None:
    assert audit.route_target("GET", "/v1/corpora/{corpus_id}") is not None
    assert audit.route_target("GET", "/v1/corpora/some-real-id") is None
    assert audit.route_target("GET", f"/v1/{CANARY}") is None


def test_an_actor_must_be_an_id_the_application_generated() -> None:
    with pytest.raises(Refused):
        Actor.session(CANARY)
    with pytest.raises(Refused):
        Actor(audit.ActorKind.ANONYMOUS, new_id())
    with pytest.raises(Refused):
        Actor(audit.ActorKind.KEY, None)


def test_a_wrong_target_kind_or_outcome_writes_nothing(ctx: AppContext) -> None:
    actor = Actor.session(new_id())
    assert not audit.record(ctx, actor, Action.CORPUS_UPDATE, target=Target(TargetType.DOCUMENT, new_id()))
    assert not audit.record(ctx, actor, Action.CORPUS_UPDATE, outcome=Outcome.FORBIDDEN)
    assert not audit.record(ctx, actor, Action.CORPUS_UPDATE, team_id=CANARY)
    assert _rows(ctx) == []


def test_a_refused_value_never_reaches_the_log(ctx: AppContext, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger="ragcentre.audit"):
        assert not audit.record(ctx, Actor.session(new_id()), Action.CORPUS_UPDATE, team_id=CANARY)
    assert caplog.records
    assert CANARY not in caplog.text and all(CANARY not in str(r.__dict__) for r in caplog.records)


def test_a_failing_write_is_swallowed(ctx: AppContext, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_: object, **__: object) -> None:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(ctx.db, "execute", boom)
    assert audit.record(ctx, Actor.anonymous(), Action.AUTH_LOGOUT) is False


def test_denied_rows_are_capped_per_actor_in_any_sliding_minute(ctx: AppContext) -> None:
    now = [1000.0]
    ctx.audit.denied.clock = lambda: now[0]
    prober, other = Actor.key(new_id()), Actor.session(new_id())
    written = 0
    for i in range(500):
        now[0] = 1000.0 + i * 0.1  # 500 calls over 50 seconds
        written += audit.record(ctx, prober, Action.DENIED, target=_route(), outcome=Outcome.NOT_FOUND)
    assert written == ctx.settings.audit_denied_per_minute == 30
    assert ctx.audit.denied.dropped == 470
    assert audit.record(ctx, other, Action.DENIED, target=_route())  # another principal is not affected
    now[0] += 61  # a minute later the prober may be recorded again, up to the cap
    assert sum(audit.record(ctx, prober, Action.DENIED, target=_route()) for _ in range(100)) == 30
    assert ctx.db.scalar("SELECT COUNT(*) FROM audit_events") == 61


def test_the_cap_is_a_setting(ctx: AppContext) -> None:
    ctx.settings = ctx.settings.with_(audit_denied_per_minute=3)
    actor = Actor.key(new_id())
    assert sum(audit.record(ctx, actor, Action.DENIED, target=_route()) for _ in range(10)) == 3


def test_ordinary_actions_are_not_capped(ctx: AppContext) -> None:
    actor = Actor.session(new_id())
    assert sum(audit.record(ctx, actor, Action.AUTH_LOGOUT) for _ in range(100)) == 100


def test_query_counts_group_by_team_hour_and_caller_kind(ctx: AppContext) -> None:
    for _ in range(1000):
        audit.count_query(ctx, "team-main", "session")
    audit.count_query(ctx, "team-main", "key")
    audit.count_query(ctx, "team-main", "none")  # not a caller kind
    rows = {(r["team_id"], r["principal_kind"]): r["count"] for r in ctx.db.all("SELECT * FROM team_query_counts")}
    assert rows == {("team-main", "session"): 1000, ("team-main", "key"): 1}
    assert ctx.db.scalar("SELECT COUNT(*) FROM audit_events") == 0


def _seed(ctx: AppContext, n: int, at: str | None = None) -> None:
    for _ in range(n):
        audit.record(ctx, Actor.session(new_id()), Action.CORPUS_UPDATE, team_id="team-main",
                     target=Target(TargetType.CORPUS, new_id()))  # fmt: skip
    if at is not None:
        ctx.db.execute("UPDATE audit_events SET at = ?", (at,))


def test_purge_removes_rows_and_counters_past_their_retention(ctx: AppContext) -> None:
    _seed(ctx, 5, at=after(-181 * 86400))
    _seed(ctx, 3)
    for age in (366, 1):
        ctx.db.execute("INSERT INTO team_query_counts VALUES ('team-main', ?, 'key', 7)", (after(-age * 86400)[:13],))
    assert audit.purge(ctx, dry_run=True) == audit.Purged(5, 1)
    assert ctx.db.scalar("SELECT COUNT(*) FROM audit_events") == 8
    assert audit.purge(ctx) == audit.Purged(5, 1)
    assert ctx.db.scalar("SELECT COUNT(*) FROM audit_events") == 3
    assert ctx.db.scalar("SELECT COUNT(*) FROM team_query_counts") == 1


def test_purge_enforces_the_size_cap_oldest_first(ctx: AppContext) -> None:
    _seed(ctx, 300)
    ids = [r["id"] for r in _rows(ctx)]
    total = audit.stored_bytes(ctx)
    ctx.settings = ctx.settings.with_(audit_max_bytes=total // 2)
    purged = audit.purge(ctx)
    left = [r["id"] for r in _rows(ctx)]
    assert 0 < purged.events < 300 and len(left) == 300 - purged.events
    assert left == ids[-len(left) :], "the newest rows survive and the oldest go"
    assert audit.stored_bytes(ctx) <= total // 2
    assert audit.stored_bytes(ctx) > total // 2 - 200  # it did not purge more than the cap needs
    ctx.settings = ctx.settings.with_(audit_max_bytes=0)
    audit.purge(ctx)
    assert ctx.db.scalar("SELECT COUNT(*) FROM audit_events") == 0


def test_no_cap_pressure_purges_nothing(ctx: AppContext) -> None:
    _seed(ctx, 20)
    assert audit.purge(ctx) == audit.Purged(0, 0)
