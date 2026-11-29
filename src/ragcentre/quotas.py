"""Per-team quotas: how many runs a team may ingest at once, and what it may spend on a shared provider.

Three tables, all in ``ragcentre.db`` (a cache clear never resets a budget):

- ``team_limits``: ``ingest_concurrency``. ``NULL`` follows the deployment default
  (``RAGCENTRE_TEAM_INGEST_CONCURRENCY``, unlimited unless set) and ``0`` pauses the team's ingestion.
- ``team_provider_budgets``: tokens per UTC day one team may spend on one shared provider. No row, no limit.
- ``team_usage``: tokens and calls per team, provider and UTC day. Charged on every LLM and embedding call,
  keyed by the team that owns the corpus the work belongs to, whoever asked.

Only platform administrators set limits and budgets (the routes and the CLI that call these functions are
administrator-only). A team reads its own usage and limits and nobody else's: every function takes the team
id, and the error a budget overrun raises names only that team's own spend and the provider's name.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from ragcentre.db.connection import Database
from ragcentre.enrichment import CHARS_PER_TOKEN
from ragcentre.errors import ExecutionError, NotFound, ValidationFailed
from ragcentre.timeutil import now_iso

BUDGET_EXCEEDED: Final = "llm_budget_exceeded"
MAX_CONCURRENCY: Final = 1000
MAX_BUDGET: Final = 10**13
USAGE_DAYS: Final = 30


def today() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


def estimate_tokens(chars: int) -> int:
    """A rough token count for text of ``chars`` characters, for providers that report none."""
    return chars // CHARS_PER_TOKEN + 1


# ---- ingest concurrency -------------------------------------------------------------------------


def get_ingest_concurrency(db: Database, team_id: str) -> int | None:
    """The team's own cap, or ``None`` when it follows the deployment default."""
    value = db.scalar("SELECT ingest_concurrency FROM team_limits WHERE team_id = ?", (team_id,))
    return None if value is None else int(value)


def set_ingest_concurrency(db: Database, team_id: str, value: int | None) -> None:
    """Set a team's cap (``0`` pauses it) or, with ``None``, return it to the deployment default."""
    if value is not None and not 0 <= value <= MAX_CONCURRENCY:
        raise ValidationFailed(f"ingest_concurrency must be between 0 and {MAX_CONCURRENCY}, or null for the default.")
    with db.write() as conn:
        _require_team(conn, team_id)
        conn.execute(
            "INSERT INTO team_limits (team_id, ingest_concurrency, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT (team_id) DO UPDATE SET ingest_concurrency = excluded.ingest_concurrency, "
            "updated_at = excluded.updated_at",
            (team_id, value, now_iso()),
        )


def effective_ingest_concurrency(db: Database, default: int | None, team_id: str) -> int | None:
    """The cap that applies to the team: its own, else the deployment default (``None`` is no cap)."""
    own = get_ingest_concurrency(db, team_id)
    return default if own is None else own


def queue_counts(db: Database, team_id: str) -> tuple[int, int]:
    """The team's node runs that are running (under a lease that has not expired) and that are waiting."""
    row = db.one(
        "SELECT COALESCE(SUM(r.status = 'running' AND r.lease_expires_at >= ?), 0) AS running, "
        "COALESCE(SUM(r.status = 'pending'), 0) AS queued FROM node_runs r "
        "WHERE r.corpus_id IN (SELECT id FROM corpora WHERE team_id = ?) AND r.status IN ('pending', 'running')",
        (now_iso(), team_id),
    )
    assert row is not None
    return int(row["running"]), int(row["queued"])


def _require_team(conn: sqlite3.Connection, team_id: str) -> None:
    if conn.execute("SELECT 1 FROM teams WHERE id = ?", (team_id,)).fetchone() is None:
        raise NotFound(f"Team {team_id} was not found.")


# ---- daily token budgets on shared providers ------------------------------------------------------


def get_budget(db: Database, team_id: str, provider_id: str) -> int | None:
    value = db.scalar(
        "SELECT daily_token_budget FROM team_provider_budgets WHERE team_id = ? AND provider_id = ?",
        (team_id, provider_id),
    )
    return None if value is None else int(value)


def set_budget(db: Database, team_id: str, provider_id: str, tokens: int | None) -> None:
    """Cap the tokens a team may spend on a shared provider per UTC day, or lift the cap with ``None``."""
    if tokens is not None and not 0 <= tokens <= MAX_BUDGET:
        raise ValidationFailed(f"daily_token_budget must be between 0 and {MAX_BUDGET}, or null for no limit.")
    with db.write() as conn:
        _require_team(conn, team_id)
        provider = conn.execute("SELECT name, team_id, shared FROM providers WHERE id = ?", (provider_id,)).fetchone()
        if provider is None:
            raise NotFound(f"Provider {provider_id} was not found.")
        if provider["team_id"] is not None or not provider["shared"]:
            raise ValidationFailed(
                f"{provider['name']} is not a shared provider. A team's own providers carry their own "
                "daily_token_budget setting."
            )
        if tokens is None:
            conn.execute(
                "DELETE FROM team_provider_budgets WHERE team_id = ? AND provider_id = ?", (team_id, provider_id)
            )
        else:
            conn.execute(
                "INSERT INTO team_provider_budgets (team_id, provider_id, daily_token_budget, updated_at) "
                "VALUES (?, ?, ?, ?) ON CONFLICT (team_id, provider_id) DO UPDATE SET "
                "daily_token_budget = excluded.daily_token_budget, updated_at = excluded.updated_at",
                (team_id, provider_id, tokens, now_iso()),
            )


def find_shared_provider(db: Database, ref: str) -> dict[str, Any] | None:
    """A platform-published shared provider by id or name."""
    row = db.one(
        "SELECT id, name FROM providers WHERE team_id IS NULL AND shared = 1 AND (id = ? OR name = ?)", (ref, ref)
    )
    return None if row is None else dict(row)


def budgets(db: Database, team_id: str) -> list[dict[str, Any]]:
    """A team's budgets with the name of each provider, ordered by name."""
    rows = db.all(
        "SELECT b.provider_id, p.name AS provider_name, b.daily_token_budget "
        "FROM team_provider_budgets b JOIN providers p ON p.id = b.provider_id "
        "WHERE b.team_id = ? ORDER BY p.name",
        (team_id,),
    )
    return [dict(r) for r in rows]


# ---- usage ---------------------------------------------------------------------------------------


def charge(db: Database, team_id: str, provider_id: str, tokens: int, calls: int = 1) -> None:
    """Add one call's spend to the team's row for today. Atomic, so parallel calls never lose a charge."""
    db.execute(
        "INSERT INTO team_usage (team_id, provider_id, day, tokens, calls) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT (team_id, provider_id, day) DO UPDATE SET tokens = tokens + excluded.tokens, "
        "calls = calls + excluded.calls",
        (team_id, provider_id, today(), max(0, int(tokens)), calls),
    )


def used_today(db: Database, team_id: str, provider_id: str) -> int:
    value = db.scalar(
        "SELECT tokens FROM team_usage WHERE team_id = ? AND provider_id = ? AND day = ?",
        (team_id, provider_id, today()),
    )
    return int(value or 0)


def usage(db: Database, team_id: str, days: int = USAGE_DAYS) -> list[dict[str, Any]]:
    """One team's spend per provider and day, newest day first, for the last ``days`` UTC days."""
    since = (datetime.now(UTC) - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    rows = db.all(
        "SELECT u.day, u.provider_id, COALESCE(p.name, u.provider_id) AS provider_name, u.tokens, u.calls "
        "FROM team_usage u LEFT JOIN providers p ON p.id = u.provider_id "
        "WHERE u.team_id = ? AND u.day >= ? ORDER BY u.day DESC, provider_name",
        (team_id, since),
    )
    return [dict(r) for r in rows]


def check_budget(db: Database, team_id: str, provider_id: str, provider_name: str, estimate: int) -> None:
    """Refuse work that would take a team past its daily budget on a shared provider.

    The message names the caller's team, its own spend and the provider's name, nothing of other teams.
    Concurrent runs check independently, so a budget can be passed by at most the runs in flight at once."""
    budget = get_budget(db, team_id, provider_id)
    if budget is None:
        return
    used = used_today(db, team_id, provider_id)
    if used + estimate > budget:
        slug = db.scalar("SELECT slug FROM teams WHERE id = ?", (team_id,))
        raise ExecutionError(
            BUDGET_EXCEEDED,
            f"Team {slug} has used {used} of its {budget} tokens on {provider_name} today (UTC) and this work "
            f"needs about {estimate} more. Retry tomorrow, or ask a platform administrator to raise the team's "
            "daily token budget for this provider.",
            provider=provider_name,
        )
