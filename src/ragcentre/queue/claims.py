"""Claiming work (section 12.2): leases, heartbeat, completion, failure and retries.

A node run is claimable when it is pending and due, or running with an expired lease, and every
upstream run for the same document has succeeded at the same document revision. Claiming is fair between
teams and capped per team (``claim_run``); completion is conditional on the claim still being valid.
"""

from __future__ import annotations

import json
import random
import time
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ragcentre.errors import ExecutionError
from ragcentre.logs import redact
from ragcentre.timeutil import after, now_iso, parse_iso

if TYPE_CHECKING:
    from ragcentre.context import AppContext


@dataclass(frozen=True)
class ClaimedRun:
    id: int
    corpus_id: str
    document_id: str
    node_fp: str
    node_type: str
    doc_revision: int
    attempt: int
    worker_id: str
    lease_expires_at: str


def _row_to_claim(row: Any) -> ClaimedRun:
    return ClaimedRun(
        id=int(row["id"]),
        corpus_id=row["corpus_id"],
        document_id=row["document_id"],
        node_fp=row["node_fp"],
        node_type=row["node_type"],
        doc_revision=int(row["doc_revision"]),
        attempt=int(row["attempt"]),
        worker_id=str(row["worker_id"]),
        lease_expires_at=str(row["lease_expires_at"]),
    )


# Phase one: the teams that have a run due to be claimed, oldest claim first (never-claimed before any), not
# paused. ``l.ingest_concurrency`` is the team's own cap; NULL follows the deployment default. A paused team is
# never offered, so it blocks nobody. Each probe walks the team's corpora through ``node_runs_corpus_claim``.
_CANDIDATE_TEAMS = """
SELECT t.id AS team_id, l.ingest_concurrency AS cap
FROM teams t
LEFT JOIN team_claim_state s ON s.team_id = t.id
LEFT JOIN team_limits l ON l.team_id = t.id
WHERE (l.ingest_concurrency IS NULL OR l.ingest_concurrency > 0)
  AND EXISTS (
    SELECT 1 FROM corpora c
    WHERE c.team_id = t.id
      AND (EXISTS (SELECT 1 FROM node_runs r
                   WHERE r.corpus_id = c.id AND r.status = 'pending' AND r.run_after <= :now)
        OR EXISTS (SELECT 1 FROM node_runs r
                   WHERE r.corpus_id = c.id AND r.status = 'running' AND r.lease_expires_at < :now)))
ORDER BY s.last_claimed_at, t.id
"""

# Runs each team holds right now, derived from the runs themselves: a run counts while it is running under a
# lease that has not expired. A worker that died stops counting when its lease runs out, so nothing can drift.
_RUNNING_BY_TEAM = """
SELECT c.team_id AS team_id, COUNT(*) AS running
FROM node_runs r JOIN corpora c ON c.id = r.corpus_id
WHERE r.status = 'running' AND r.lease_expires_at >= :now
GROUP BY c.team_id
"""

# Phase two: the team's best claimable run. A run is claimable when it is pending and due, or running with an
# expired lease, and every upstream run for the same document has succeeded at the same document revision.
# The team's corpora are joined to ``node_runs_corpus_claim`` (forced, because the planner would otherwise walk the
# open runs of every team through ``node_runs_claim``), so the cost follows the team's open runs, not the queue.
_CLAIM_FOR_TEAM = """
UPDATE node_runs
SET status = 'running', attempt = attempt + 1, worker_id = :worker,
    lease_expires_at = :lease, started_at = :now
WHERE id = (
  SELECT r.id FROM corpora c
  JOIN node_runs r INDEXED BY node_runs_corpus_claim ON r.corpus_id = c.id
  WHERE c.team_id = :team
    AND r.status IN ('pending', 'running')
    AND ((r.status = 'pending' AND r.run_after <= :now)
      OR (r.status = 'running' AND r.lease_expires_at < :now))
    AND EXISTS (SELECT 1 FROM documents d WHERE d.id = r.document_id
                AND d.status = 'active' AND d.revision = r.doc_revision)
    AND NOT EXISTS (
      SELECT 1 FROM node_edges e
      LEFT JOIN node_runs u
        ON u.document_id = r.document_id AND u.node_fp = e.upstream_fp
      WHERE e.node_fp = r.node_fp
        AND (u.id IS NULL OR u.status != 'succeeded' OR u.doc_revision != r.doc_revision))
  ORDER BY r.priority DESC, r.id
  LIMIT 1)
RETURNING id, corpus_id, document_id, node_fp, doc_revision, attempt, worker_id, lease_expires_at,
          (SELECT n.type FROM nodes n WHERE n.fingerprint = node_runs.node_fp) AS node_type
"""


def claim_run(ctx: AppContext, worker_id: str) -> ClaimedRun | None:
    """Claim the next node run, one team at a time.

    Inside the single-writer transaction: pick the team that was claimed for longest ago and is neither paused
    nor at its concurrency cap, then claim that team's best run. A team with nothing claimable right now (its
    runs wait on upstream runs) is passed over, so it cannot hold others back. Counting and claiming share one
    transaction, so concurrent claimers never push a team past its cap."""
    now = now_iso()
    lease = after(ctx.settings.lease_seconds)
    default_cap = ctx.settings.team_ingest_concurrency
    with ctx.db.write() as conn:
        teams = conn.execute(_CANDIDATE_TEAMS, {"now": now}).fetchall()
        running: dict[str, int] = {}
        if default_cap is not None or any(t["cap"] is not None for t in teams):
            running = {r["team_id"]: int(r["running"]) for r in conn.execute(_RUNNING_BY_TEAM, {"now": now})}
        for team in teams:
            cap = team["cap"] if team["cap"] is not None else default_cap
            if cap is not None and running.get(team["team_id"], 0) >= cap:
                continue
            row = conn.execute(
                _CLAIM_FOR_TEAM, {"worker": worker_id, "lease": lease, "now": now, "team": team["team_id"]}
            ).fetchone()
            if row is not None:
                conn.execute(
                    "INSERT INTO team_claim_state (team_id, last_claimed_at) VALUES (?, ?) "
                    "ON CONFLICT (team_id) DO UPDATE SET last_claimed_at = excluded.last_claimed_at",
                    (team["team_id"], now),
                )
                return _row_to_claim(row)
    return None


def extend_lease(ctx: AppContext, claim: ClaimedRun) -> bool:
    new_lease = after(ctx.settings.lease_seconds)
    cur = ctx.db.execute(
        "UPDATE node_runs SET lease_expires_at = ? WHERE id = ? AND worker_id = ? AND attempt = ?",
        (new_lease, claim.id, claim.worker_id, claim.attempt),
    )
    return cur.rowcount == 1


def is_current(ctx: AppContext, claim: ClaimedRun) -> bool:
    row = ctx.db.one(
        "SELECT r.doc_revision FROM node_runs r JOIN documents d ON d.id = r.document_id "
        "WHERE r.id = ? AND r.worker_id = ? AND r.attempt = ? AND d.status = 'active' "
        "AND r.doc_revision = d.revision AND r.status IN ('running', 'succeeded')",
        (claim.id, claim.worker_id, claim.attempt),
    )
    return row is not None and int(row["doc_revision"]) == claim.doc_revision


def complete(ctx: AppContext, claim: ClaimedRun, stats: dict[str, Any]) -> bool:
    now = now_iso()
    cur = ctx.db.execute(
        "UPDATE node_runs SET status = 'succeeded', finished_at = ?, stats = ?, error_code = NULL, "
        "error_message = NULL, lease_expires_at = NULL WHERE id = ? AND worker_id = ? AND attempt = ? "
        "AND doc_revision = ?",
        (now, json.dumps(stats), claim.id, claim.worker_id, claim.attempt, claim.doc_revision),
    )
    return cur.rowcount == 1


def _backoff_seconds(attempt: int, max_attempts: int, retry_after: float | None) -> float:
    if attempt >= max_attempts:
        return 0.0
    base = min(300.0, 2.0 * 2.0**attempt)
    jittered = base * random.uniform(0.5, 1.5)
    if retry_after is not None and retry_after > jittered:
        return retry_after
    return jittered


def fail(ctx: AppContext, claim: ClaimedRun, error: ExecutionError) -> bool:
    """Record a failure; retryable errors reschedule, permanent errors fail the run."""
    permanent = not error.retryable or claim.attempt >= ctx.settings.max_attempts
    now = now_iso()
    message = redact(error.message)[:2000]
    if permanent:
        status = "failed"
        run_after = now
    else:
        status = "pending"
        run_after = after(_backoff_seconds(claim.attempt, ctx.settings.max_attempts, error.retry_after))
    cur = ctx.db.execute(
        "UPDATE node_runs SET status = ?, finished_at = ?, error_code = ?, error_message = ?, "
        "run_after = ?, lease_expires_at = NULL, worker_id = NULL WHERE id = ? AND worker_id = ? "
        "AND attempt = ? AND doc_revision = ?",
        (
            status,
            now if permanent else None,
            error.code,
            message,
            run_after,
            claim.id,
            claim.worker_id,
            claim.attempt,
            claim.doc_revision,
        ),
    )
    return cur.rowcount == 1


def _validate_lease(lease: str | None) -> bool:
    if not lease:
        return False
    try:
        return parse_iso(lease).timestamp() >= time.time() - 1
    except (ValueError, OSError):
        return False


def claim_task(ctx: AppContext, worker_id: str) -> Any | None:
    now = now_iso()
    lease = after(ctx.settings.lease_seconds)
    with ctx.db.write() as conn:
        row = conn.execute(
            "UPDATE tasks SET status = 'running', attempt = attempt + 1, worker_id = :worker, "
            "lease_expires_at = :lease WHERE id = (SELECT id FROM tasks WHERE "
            "((status = 'pending' AND run_after <= :now) OR (status = 'running' AND lease_expires_at < :now)) "
            "ORDER BY id LIMIT 1) RETURNING *",
            {"worker": worker_id, "lease": lease, "now": now},
        ).fetchone()
    return None if row is None else dict(row)


def extend_task_lease(ctx: AppContext, task_id: int, worker_id: str, attempt: int) -> bool:
    cur = ctx.db.execute(
        "UPDATE tasks SET lease_expires_at = ? WHERE id = ? AND worker_id = ? AND attempt = ? AND status = 'running'",
        (after(ctx.settings.lease_seconds), task_id, worker_id, attempt),
    )
    return cur.rowcount == 1


def complete_task(ctx: AppContext, task_id: int, worker_id: str, attempt: int) -> bool:
    cur = ctx.db.execute(
        "UPDATE tasks SET status = 'succeeded', finished_at = ?, error_message = NULL, lease_expires_at = NULL, "
        "worker_id = NULL WHERE id = ? AND worker_id = ? AND attempt = ?",
        (now_iso(), task_id, worker_id, attempt),
    )
    return cur.rowcount == 1


def fail_task(ctx: AppContext, task_id: int, worker_id: str, attempt: int, error: ExecutionError) -> bool:
    permanent = not error.retryable or attempt >= ctx.settings.max_attempts
    if permanent:
        status = "failed"
        run_after = now_iso()
    else:
        status = "pending"
        run_after = after(_backoff_seconds(attempt, ctx.settings.max_attempts, error.retry_after))
    cur = ctx.db.execute(
        "UPDATE tasks SET status = ?, error_message = ?, run_after = ?, lease_expires_at = NULL, worker_id = NULL "
        "WHERE id = ? AND worker_id = ? AND attempt = ?",
        (status, redact(error.message)[:2000], run_after, task_id, worker_id, attempt),
    )
    return cur.rowcount == 1


def new_worker_id() -> str:
    return f"{uuid.uuid4().hex[:12]}"
