"""Claiming is fair between teams and capped per team (per-team quotas and fair scheduling)."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from ragcentre.context import AppContext, open_context
from ragcentre.hashing import new_id
from ragcentre.queue.claims import ClaimedRun, claim_run, complete
from ragcentre.quotas import set_ingest_concurrency
from ragcentre.settings import Settings
from ragcentre.teams import create_team
from ragcentre.timeutil import after, now_iso

PAST = "2000-01-01T00:00:00.000000Z"


def make_ctx(tmp_path: Path, **settings: object) -> AppContext:
    return open_context(Settings(data_dir=tmp_path / "data", workers=0, discovery_urls="off").with_(**settings))


@pytest.fixture
def ctx(tmp_path: Path) -> Iterator[AppContext]:
    context = make_ctx(tmp_path)
    yield context
    context.close()


def seed_runs(ctx: AppContext, team_id: str, count: int, *, node_fp: str = "fp-parse") -> list[int]:
    """``count`` pending runs, one per document, in a new corpus of the team. Returns the run ids in order."""
    corpus_id, now = new_id(), now_iso()
    ids: list[int] = []
    with ctx.db.write() as conn:
        conn.execute(
            "INSERT INTO corpora (id, team_id, name, metadata_schema, created_at) VALUES (?, ?, ?, '{}', ?)",
            (corpus_id, team_id, f"c-{corpus_id[:8]}", now),
        )
        for _ in range(count):
            doc = new_id()
            conn.execute(
                "INSERT INTO documents (id, corpus_id, filename, mime_type, size_bytes, content_sha256, metadata, "
                "attributes, revision, status, created_at, updated_at) "
                "VALUES (?, ?, 'f.txt', 'text/plain', 1, 'x', '{}', '{}', 1, 'active', ?, ?)",
                (doc, corpus_id, now, now),
            )
            cur = conn.execute(
                "INSERT INTO node_runs (corpus_id, document_id, node_fp, doc_revision, status, run_after) "
                "VALUES (?, ?, ?, 1, 'pending', ?)",
                (corpus_id, doc, node_fp, now),
            )
            assert cur.lastrowid is not None
            ids.append(cur.lastrowid)
    return ids


def team_of(ctx: AppContext, claim: ClaimedRun) -> str:
    return str(ctx.db.scalar("SELECT team_id FROM corpora WHERE id = ?", (claim.corpus_id,)))


def drain_order(ctx: AppContext, limit: int) -> list[str]:
    """Team ids of the next ``limit`` claims, completing each run as it is claimed."""
    order: list[str] = []
    for _ in range(limit):
        claim = claim_run(ctx, "w")
        if claim is None:
            break
        order.append(team_of(ctx, claim))
        complete(ctx, claim, {})
    return order


def running(ctx: AppContext, team_id: str) -> int:
    return int(
        ctx.db.scalar(
            "SELECT COUNT(*) FROM node_runs r JOIN corpora c ON c.id = r.corpus_id "
            "WHERE c.team_id = ? AND r.status = 'running'",
            (team_id,),
        )
    )


def test_claims_rotate_between_teams_oldest_claim_first(ctx: AppContext) -> None:
    a, b = create_team(ctx.db, "A")["id"], create_team(ctx.db, "B")["id"]
    seed_runs(ctx, a, 6)
    seed_runs(ctx, b, 3)
    order = drain_order(ctx, 9)
    assert sorted(order) == sorted([a] * 6 + [b] * 3)
    # While both have work the two teams alternate; the order never lets one team take two turns in a row.
    assert all(order[i] != order[i + 1] for i in range(5))
    assert order[:2] in ([a, b], [b, a])


def test_a_team_that_was_never_claimed_goes_before_one_that_was(ctx: AppContext) -> None:
    a, b = create_team(ctx.db, "A")["id"], create_team(ctx.db, "B")["id"]
    seed_runs(ctx, a, 4)
    ctx.db.execute("INSERT INTO team_claim_state (team_id, last_claimed_at) VALUES (?, ?)", (a, now_iso()))
    seed_runs(ctx, b, 1)
    assert drain_order(ctx, 1) == [b]


def test_a_deep_backlog_does_not_delay_another_teams_single_run(ctx: AppContext) -> None:
    a, b = create_team(ctx.db, "A")["id"], create_team(ctx.db, "B")["id"]
    seed_runs(ctx, a, 200)
    seed_runs(ctx, b, 1)
    order = drain_order(ctx, 3)
    assert b in order[:2]


def test_with_one_team_claims_follow_priority_then_id_with_no_cap(ctx: AppContext) -> None:
    a = create_team(ctx.db, "A")["id"]
    ids = seed_runs(ctx, a, 12)
    ctx.db.execute("UPDATE node_runs SET priority = 5 WHERE id = ?", (ids[7],))
    claims = [claim_run(ctx, f"w{i}") for i in range(12)]
    assert [c.id for c in claims if c] == [ids[7], *[i for i in ids if i != ids[7]]]
    assert claim_run(ctx, "w-extra") is None
    assert running(ctx, a) == 12  # no cap: every claim was granted while the others were still running


def test_a_cap_limits_a_team_and_leaves_other_teams_their_turn(ctx: AppContext) -> None:
    a, b = create_team(ctx.db, "A")["id"], create_team(ctx.db, "B")["id"]
    seed_runs(ctx, a, 5)
    seed_runs(ctx, b, 2)
    set_ingest_concurrency(ctx.db, a, 2)
    first = [claim_run(ctx, f"w{i}") for i in range(6)]
    teams = [team_of(ctx, c) for c in first if c]
    assert teams.count(a) == 2 and teams.count(b) == 2 and len(teams) == 4
    assert claim_run(ctx, "w-more") is None  # A is at its cap and B has nothing left
    assert running(ctx, a) == 2
    done = next(c for c in first if c and team_of(ctx, c) == a)
    assert complete(ctx, done, {})
    again = claim_run(ctx, "w-again")
    assert again is not None and team_of(ctx, again) == a


def test_a_cap_of_zero_pauses_one_team_while_the_other_proceeds(ctx: AppContext) -> None:
    a, b = create_team(ctx.db, "A")["id"], create_team(ctx.db, "B")["id"]
    seed_runs(ctx, a, 3)
    seed_runs(ctx, b, 3)
    set_ingest_concurrency(ctx.db, a, 0)
    assert drain_order(ctx, 10) == [b, b, b]
    assert claim_run(ctx, "w") is None
    set_ingest_concurrency(ctx.db, a, None)  # back to the default: the backlog flows again
    assert drain_order(ctx, 10) == [a, a, a]


def test_the_deployment_default_applies_unless_a_team_has_its_own_cap(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path, team_ingest_concurrency=1)
    try:
        a, b = create_team(ctx.db, "A")["id"], create_team(ctx.db, "B")["id"]
        seed_runs(ctx, a, 4)
        seed_runs(ctx, b, 4)
        set_ingest_concurrency(ctx.db, b, 3)
        claims = [claim_run(ctx, f"w{i}") for i in range(10)]
        teams = [team_of(ctx, c) for c in claims if c]
        assert teams.count(a) == 1 and teams.count(b) == 3
    finally:
        ctx.close()


def test_running_counts_come_from_the_runs_and_survive_a_crash(ctx: AppContext) -> None:
    a = create_team(ctx.db, "A")["id"]
    seed_runs(ctx, a, 3)
    set_ingest_concurrency(ctx.db, a, 1)
    crashed = claim_run(ctx, "worker-that-dies")
    assert crashed is not None
    # The worker is gone and never reports back. Its run still counts while its lease is valid ...
    assert claim_run(ctx, "other") is None
    # ... and stops counting when the lease runs out: the same run is recovered, and the count is exact again.
    ctx.db.execute("UPDATE node_runs SET lease_expires_at = ? WHERE id = ?", (PAST, crashed.id))
    recovered = claim_run(ctx, "other")
    assert recovered is not None and recovered.id == crashed.id and recovered.attempt == 2
    assert running(ctx, a) == 1
    assert claim_run(ctx, "third") is None
    complete(ctx, recovered, {})
    nxt = claim_run(ctx, "third")
    assert nxt is not None and nxt.id != crashed.id


def test_a_team_whose_runs_all_wait_on_upstream_does_not_hold_others_back(ctx: AppContext) -> None:
    a, b = create_team(ctx.db, "A")["id"], create_team(ctx.db, "B")["id"]
    seed_runs(ctx, a, 2, node_fp="fp-child")
    ctx.db.execute("INSERT INTO node_edges (node_fp, upstream_fp, position) VALUES ('fp-child', 'fp-parent', 0)")
    seed_runs(ctx, b, 1)
    claim = claim_run(ctx, "w")
    assert claim is not None and team_of(ctx, claim) == b
    assert claim_run(ctx, "w2") is None  # A's runs are blocked, B has nothing else


def test_an_expired_lease_is_reclaimed_for_a_team_with_no_cap(ctx: AppContext) -> None:
    a = create_team(ctx.db, "A")["id"]
    seed_runs(ctx, a, 1)
    first = claim_run(ctx, "w1")
    assert first is not None
    ctx.db.execute("UPDATE node_runs SET lease_expires_at = ? WHERE id = ?", (PAST, first.id))
    second = claim_run(ctx, "w2")
    assert second is not None and second.id == first.id and second.worker_id == "w2"


def test_a_leased_run_is_not_reclaimed_before_its_lease_ends(ctx: AppContext) -> None:
    a = create_team(ctx.db, "A")["id"]
    seed_runs(ctx, a, 1)
    assert claim_run(ctx, "w1") is not None
    ctx.db.execute("UPDATE node_runs SET lease_expires_at = ?", (after(30),))
    assert claim_run(ctx, "w2") is None


def test_concurrent_claimers_never_push_a_team_past_its_cap(tmp_path: Path) -> None:
    cap, n_threads = 3, 8
    ctx = make_ctx(tmp_path)
    try:
        a, b = create_team(ctx.db, "A")["id"], create_team(ctx.db, "B")["id"]
        seed_runs(ctx, a, 60)
        seed_runs(ctx, b, 20)
        set_ingest_concurrency(ctx.db, a, cap)
        set_ingest_concurrency(ctx.db, b, 2)
        observed: list[tuple[int, int]] = []
        claimed: list[int] = []
        lock = threading.Lock()
        barrier = threading.Barrier(n_threads)

        def work(index: int) -> None:
            barrier.wait(timeout=10)
            idle = 0
            while idle < 200:
                claim = claim_run(ctx, f"w{index}")
                if claim is None:
                    idle += 1
                    threading.Event().wait(0.002)
                    continue
                idle = 0
                seen = (running(ctx, a), running(ctx, b))
                with lock:
                    observed.append(seen)
                    claimed.append(claim.id)
                threading.Event().wait(0.003)  # the run takes a moment, so claims overlap
                complete(ctx, claim, {})

        threads = [threading.Thread(target=work, args=(i,)) for i in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=120)
        assert len(claimed) == 80 and len(set(claimed)) == 80
        assert max(x for x, _ in observed) <= cap and max(y for _, y in observed) <= 2
        assert max(x for x, _ in observed) == cap  # the cap was reached, so the test did exercise it
    finally:
        ctx.close()


def test_claiming_stamps_the_team_and_only_on_a_claim(ctx: AppContext) -> None:
    a, b = create_team(ctx.db, "A")["id"], create_team(ctx.db, "B")["id"]
    seed_runs(ctx, a, 1)
    assert ctx.db.scalar("SELECT COUNT(*) FROM team_claim_state") == 0
    assert claim_run(ctx, "w") is not None
    assert ctx.db.scalar("SELECT team_id FROM team_claim_state") == a
    assert claim_run(ctx, "w") is None  # nothing due: no row for B, and A's stamp is unchanged
    assert ctx.db.scalar("SELECT COUNT(*) FROM team_claim_state") == 1
    assert b not in {r["team_id"] for r in ctx.db.all("SELECT team_id FROM team_claim_state")}


def test_claiming_reads_the_teams_runs_through_the_corpus_index(ctx: AppContext) -> None:
    """The claim queries search by corpus (and so by team): cost follows the team's open runs, not the whole queue."""
    from ragcentre.queue import claims

    team = str(ctx.db.scalar("SELECT id FROM teams LIMIT 1"))
    params = {"worker": "w", "lease": "x", "now": now_iso(), "team": team}
    for sql in (claims._CANDIDATE_TEAMS, claims._CLAIM_FOR_TEAM):
        used = {k: v for k, v in params.items() if f":{k}" in sql}
        plan = [r["detail"] for r in ctx.db.all("EXPLAIN QUERY PLAN " + sql, used)]
        assert any("node_runs_corpus_claim" in line for line in plan), plan
        assert not any(line.startswith("SCAN") and "node_runs" in line for line in plan), plan
    # The one place a claim looks at runs of every team is the running count, and it reads only running rows.
    plan = [r["detail"] for r in ctx.db.all("EXPLAIN QUERY PLAN " + claims._RUNNING_BY_TEAM, {"now": now_iso()})]
    assert any("node_runs_claim (status=?)" in line for line in plan), plan
