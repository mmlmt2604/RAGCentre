"""The audit log: who did what in a team, and how many queries it ran.

``record`` is the only way a row enters ``audit_events``. Its signature has no place for free text: an
action comes from the registry below, a target is a typed id, an outcome is a fixed code, and the actor
and team are ids. A value that does not fit its shape (a password, a key, a query, a file name) is
refused, logged without its value, and never stored. A failed write is logged and swallowed: the audit
log must never change what a request answers.

Queries are counted per team, hour and kind of caller (``count_query``), not logged.

To audit a new action, add a member to ``Action`` and an entry to ``REGISTRY``. A new kind of target
needs a member of ``TargetType`` and a pattern in ``_TARGET_ID``.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Final, Literal

from ragcentre.ratelimit import RateWindow
from ragcentre.timeutil import after, now_iso

if TYPE_CHECKING:
    from ragcentre.api.policy import RoutePolicy
    from ragcentre.api.principal import Principal
    from ragcentre.context import AppContext

log = logging.getLogger("ragcentre.audit")


class Action(StrEnum):
    AUTH_LOGIN = "auth.login"
    AUTH_LOGIN_FAILED = "auth.login_failed"
    AUTH_LOGOUT = "auth.logout"
    AUTH_GROUPS_UNAVAILABLE = "auth.groups_unavailable"
    AUTH_PASSWORD_CHANGE = "auth.password_change"
    KEY_CREATE = "key.create"
    KEY_REVOKE = "key.revoke"
    PROVIDER_PUBLISH = "provider.publish"
    PROVIDER_ENABLE = "provider.enable"
    PROVIDER_DISABLE = "provider.disable"
    PROVIDER_CREATE = "provider.create"
    PROVIDER_UPDATE = "provider.update"
    PROVIDER_DELETE = "provider.delete"
    PROVIDER_SECRET_SET = "provider.secret_set"
    PROVIDER_SECRET_DELETE = "provider.secret_delete"
    CORPUS_CREATE = "corpus.create"
    CORPUS_UPDATE = "corpus.update"
    DOCUMENT_DELETE = "document.delete"
    PIPELINE_CREATE = "pipeline.create"
    PIPELINE_ARCHIVE = "pipeline.archive"
    PIPELINE_RETRY_FAILED = "pipeline.retry_failed"
    NODE_RUN_RETRY = "node_run.retry"
    EVAL_DATASET_DELETE = "eval_dataset.delete"
    EVAL_RUN_CREATE = "eval_run.create"
    USER_CREATE = "user.create"
    USER_UPDATE = "user.update"
    USER_DISABLE = "user.disable"
    USER_ENABLE = "user.enable"
    SETUP_LINK_CREATE = "setup_link.create"
    SETUP_LINK_REDEEM = "setup_link.redeem"
    SETUP_LINK_FAILED = "setup_link.failed"
    MEMBERSHIP_SET = "membership.set"
    MEMBERSHIP_REMOVE = "membership.remove"
    TEAM_CREATE = "team.create"
    TEAM_UPDATE = "team.update"
    TEAM_ARCHIVE = "team.archive"
    TEAM_UNARCHIVE = "team.unarchive"
    TEAM_LIMITS_SET = "team.limits_set"
    TEAM_BUDGET_SET = "team.budget_set"
    SYSTEM_GC = "system.gc"
    SYSTEM_CACHE_CLEAR = "system.cache_clear"
    DENIED = "denied"


class TargetType(StrEnum):
    USER = "user"
    KEY = "key"
    PROVIDER = "provider"
    CORPUS = "corpus"
    DOCUMENT = "document"
    PIPELINE = "pipeline"
    NODE_RUN = "node_run"
    EVAL_DATASET = "eval_dataset"
    EVAL_RUN = "eval_run"
    TEAM = "team"
    ROUTE = "route"  # a route of the policy table, for a denied call: "METHOD template"


class Outcome(StrEnum):
    OK = "ok"
    INVALID_CREDENTIALS = "invalid_credentials"
    INVALID_LINK = "invalid_link"  # a setup link that was unknown, used, replaced or expired
    # A denied call: the code of the refusal the caller received.
    FORBIDDEN = "forbidden"
    NOT_FOUND = "not_found"
    TEAM_CONFLICT = "team_conflict"
    TEAM_ARCHIVED = "team_archived"
    READ_ONLY_KEY = "read_only_token"


class ActorKind(StrEnum):
    SESSION = "session"
    KEY = "key"
    ANONYMOUS = "anonymous"


@dataclass(frozen=True, slots=True)
class ActionSpec:
    target: TargetType | None = None  # the one kind of target the action may name
    outcomes: frozenset[Outcome] = frozenset({Outcome.OK})
    default: Outcome = Outcome.OK
    capped: bool = False  # recorded at most ``audit_denied_per_minute`` times a minute per actor


_DENIALS: Final = frozenset(
    {Outcome.FORBIDDEN, Outcome.NOT_FOUND, Outcome.TEAM_CONFLICT, Outcome.TEAM_ARCHIVED, Outcome.READ_ONLY_KEY}
)
_T = TargetType

REGISTRY: Final[dict[Action, ActionSpec]] = {
    Action.AUTH_LOGIN: ActionSpec(),
    Action.AUTH_LOGIN_FAILED: ActionSpec(
        _T.USER, frozenset({Outcome.INVALID_CREDENTIALS}), Outcome.INVALID_CREDENTIALS, capped=True
    ),
    Action.AUTH_LOGOUT: ActionSpec(),
    # A provider sign-in that carried no groups claim: access was left as it was.
    Action.AUTH_GROUPS_UNAVAILABLE: ActionSpec(_T.USER),
    Action.AUTH_PASSWORD_CHANGE: ActionSpec(_T.USER),
    Action.USER_CREATE: ActionSpec(_T.USER),
    Action.USER_UPDATE: ActionSpec(_T.USER),
    Action.USER_DISABLE: ActionSpec(_T.USER),
    Action.USER_ENABLE: ActionSpec(_T.USER),
    Action.SETUP_LINK_CREATE: ActionSpec(_T.USER),
    Action.SETUP_LINK_REDEEM: ActionSpec(_T.USER),
    # The user a failed attempt named is recorded when the token matched a link, never anything the caller typed.
    Action.SETUP_LINK_FAILED: ActionSpec(_T.USER, frozenset({Outcome.INVALID_LINK}), Outcome.INVALID_LINK, capped=True),
    Action.MEMBERSHIP_SET: ActionSpec(_T.USER),
    Action.MEMBERSHIP_REMOVE: ActionSpec(_T.USER),
    Action.KEY_CREATE: ActionSpec(_T.KEY),
    Action.KEY_REVOKE: ActionSpec(_T.KEY),
    Action.PROVIDER_PUBLISH: ActionSpec(_T.PROVIDER),
    Action.PROVIDER_ENABLE: ActionSpec(_T.PROVIDER),
    Action.PROVIDER_DISABLE: ActionSpec(_T.PROVIDER),
    Action.PROVIDER_CREATE: ActionSpec(_T.PROVIDER),
    Action.PROVIDER_UPDATE: ActionSpec(_T.PROVIDER),
    Action.PROVIDER_DELETE: ActionSpec(_T.PROVIDER),
    Action.PROVIDER_SECRET_SET: ActionSpec(_T.PROVIDER),
    Action.PROVIDER_SECRET_DELETE: ActionSpec(_T.PROVIDER),
    Action.CORPUS_CREATE: ActionSpec(_T.CORPUS),
    Action.CORPUS_UPDATE: ActionSpec(_T.CORPUS),
    Action.DOCUMENT_DELETE: ActionSpec(_T.DOCUMENT),
    Action.PIPELINE_CREATE: ActionSpec(_T.PIPELINE),
    Action.PIPELINE_ARCHIVE: ActionSpec(_T.PIPELINE),
    Action.PIPELINE_RETRY_FAILED: ActionSpec(_T.PIPELINE),
    Action.NODE_RUN_RETRY: ActionSpec(_T.NODE_RUN),
    Action.EVAL_DATASET_DELETE: ActionSpec(_T.EVAL_DATASET),
    Action.EVAL_RUN_CREATE: ActionSpec(_T.EVAL_RUN),
    Action.TEAM_CREATE: ActionSpec(_T.TEAM),
    Action.TEAM_UPDATE: ActionSpec(_T.TEAM),
    Action.TEAM_ARCHIVE: ActionSpec(_T.TEAM),
    Action.TEAM_UNARCHIVE: ActionSpec(_T.TEAM),
    # Neither records the figure set (the registry has no place for one): the row says who changed which team's
    # ingest cap, or which provider's budget for that team.
    Action.TEAM_LIMITS_SET: ActionSpec(_T.TEAM),
    Action.TEAM_BUDGET_SET: ActionSpec(_T.PROVIDER),
    Action.SYSTEM_GC: ActionSpec(),
    Action.SYSTEM_CACHE_CLEAR: ActionSpec(),
    Action.DENIED: ActionSpec(_T.ROUTE, _DENIALS, Outcome.FORBIDDEN, capped=True),
}

# Every stored id is one the application generated: a UUID, a counter, or a slug. A password, a key, a
# hash or any text a person typed is none of these.
_UUID: Final = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_ID: Final = re.compile(rf"(?:{_UUID}|[0-9]{{1,18}}|[a-z][a-z0-9-]{{0,39}})")
_TARGET_ID: Final[dict[TargetType, re.Pattern[str]]] = {kind: _ID for kind in TargetType if kind is not _T.ROUTE}


class UnknownAction(ValueError):
    """The action is not in the registry."""


class Refused(ValueError):
    """A value does not have the shape the audit log stores. The message never contains the value."""


def spec_for(action: object) -> ActionSpec:
    try:
        return REGISTRY[Action(action)]  # type: ignore[arg-type]
    except (ValueError, KeyError):
        raise UnknownAction("That action is not in the audit registry.") from None


def _known_routes() -> frozenset[str]:
    from ragcentre.api.policy import ROUTES

    return frozenset(f"{r.method} {r.template}" for r in ROUTES)


@dataclass(frozen=True, slots=True)
class Target:
    """What an action acted on: a kind and an id the application generated (or, for a denied call, a route
    of the policy table)."""

    kind: TargetType
    id: str

    def __post_init__(self) -> None:
        if self.kind is _T.ROUTE:
            ok = isinstance(self.id, str) and self.id in _known_routes()
        else:
            ok = isinstance(self.id, str) and _TARGET_ID[self.kind].fullmatch(self.id) is not None
        if not ok:
            raise Refused(f"A {self.kind.value} target must be an id the application generated.")


@dataclass(frozen=True, slots=True)
class Actor:
    kind: ActorKind
    id: str | None = None

    def __post_init__(self) -> None:
        if (self.kind is ActorKind.ANONYMOUS) != (self.id is None):
            raise Refused("A session or key actor has an id and an anonymous one has none.")
        if self.id is not None and _ID.fullmatch(self.id) is None:
            raise Refused("An actor id must be an id the application generated.")

    @classmethod
    def session(cls, user_id: str) -> Actor:
        return cls(ActorKind.SESSION, user_id)

    @classmethod
    def key(cls, key_id: str) -> Actor:
        return cls(ActorKind.KEY, key_id)

    @classmethod
    def anonymous(cls) -> Actor:
        return cls(ActorKind.ANONYMOUS)

    @classmethod
    def of(cls, principal: Principal) -> Actor:
        if principal.kind == "session" and principal.user_id is not None:
            return cls.session(principal.user_id)
        if principal.kind == "key" and principal.key_id is not None:
            return cls.key(principal.key_id)
        return cls.anonymous()


@dataclass(frozen=True, slots=True)
class KeyDetails:
    """The creator and scope survive revocation. No key name, secret or hash enters the audit log."""

    creator_user_id: str
    scope: Literal["read", "full"]

    def __post_init__(self) -> None:
        if _ID.fullmatch(self.creator_user_id) is None or self.scope not in {"read", "full"}:
            raise Refused("Key details must contain a creator id and a known scope.")


@dataclass
class AuditLog:
    """Per-process state of the audit log: the cap on denied rows and when retention last ran."""

    denied: RateWindow = field(default_factory=RateWindow)
    purge_interval: float = 3600.0
    clock: Callable[[], float] = time.monotonic
    _next_purge: float = 0.0
    _purge_lock: threading.Lock = field(default_factory=threading.Lock)

    def purge_due(self) -> bool:
        """Whether an hour has passed in this process since the last scheduled purge (claims the slot)."""
        with self._purge_lock:
            now = self.clock()
            if now < self._next_purge:
                return False
            self._next_purge = now + self.purge_interval
            return True


def record(
    ctx: AppContext,
    actor: Actor,
    action: Action,
    *,
    team_id: str | None = None,
    target: Target | None = None,
    outcome: Outcome | None = None,
    key_details: KeyDetails | None = None,
) -> bool:
    """Write one audit row. Returns whether a row was written; never raises.

    ``team_id`` is the team the event belongs to, or ``None`` for an event that belongs to none (those
    are visible to platform administrators only).
    """
    try:
        spec = spec_for(action)
        if key_details is not None and action not in {Action.KEY_CREATE, Action.KEY_REVOKE}:
            raise Refused("Only key actions carry key details.")
        outcome = spec.default if outcome is None else Outcome(outcome)
        if outcome not in spec.outcomes:
            raise Refused("That outcome is not allowed for the action.")
        if target is not None and target.kind is not spec.target:
            raise Refused("That target kind is not allowed for the action.")
        if team_id is not None and _ID.fullmatch(team_id) is None:
            raise Refused("A team id must be an id the application generated.")
        if spec.capped and not ctx.audit.denied.allow(
            (action, actor.kind, actor.id), ctx.settings.audit_denied_per_minute
        ):
            return False
        ctx.db.execute(
            "INSERT INTO audit_events (at, actor_kind, actor_id, team_id, action, target_type, target_id, outcome, "
            "key_creator_user_id, key_scope) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                now_iso(),
                actor.kind.value,
                actor.id,
                team_id,
                Action(action).value,
                target.kind.value if target is not None else None,
                target.id if target is not None else None,
                outcome.value,
                key_details.creator_user_id if key_details is not None else None,
                key_details.scope if key_details is not None else None,
            ),
        )
        return True
    except Exception as exc:
        # The type and the action name only: a refused value must not reach the log either.
        log.warning("audit write failed", extra={"error": type(exc).__name__, "action": str(action)[:64]})
        return False


def record_denied(
    ctx: AppContext,
    principal: Principal,
    outcome: Outcome,
    *,
    team_id: str | None,
    route: RoutePolicy | None,
) -> bool:
    """Record that an authenticated caller was refused. An anonymous caller is never recorded: it has no
    identity to attribute the call to, and any client could flood the log with such calls."""
    if principal.kind == "none":
        return False
    target = route_target(route.method, route.template) if route is not None else None
    return record(ctx, Actor.of(principal), Action.DENIED, team_id=team_id, target=target, outcome=outcome)


def route_target(method: str, template: str) -> Target | None:
    """A denied call's target, or ``None`` when the route is not in the policy table."""
    try:
        return Target(TargetType.ROUTE, f"{method} {template}")
    except Refused:
        return None


# ---- query counters -------------------------------------------------------------------------


def count_query(ctx: AppContext, team_id: str, principal_kind: str) -> None:
    """Add one query to the team's count for this hour. Never raises."""
    try:
        if principal_kind not in ("session", "key"):
            return
        ctx.db.execute(
            "INSERT INTO team_query_counts (team_id, hour, principal_kind, count) VALUES (?, ?, ?, 1) "
            "ON CONFLICT (team_id, hour, principal_kind) DO UPDATE SET count = count + 1",
            (team_id, now_iso()[:13], principal_kind),
        )
    except Exception as exc:
        log.warning("query count failed", extra={"error": type(exc).__name__})


# ---- retention ------------------------------------------------------------------------------

# A row's size is its columns' bytes plus a fixed allowance for the row header, rowid and index entries.
_ROW_OVERHEAD: Final = 96
_EVENT_SIZE: Final = (
    f"({_ROW_OVERHEAD} + length(at) + length(actor_kind) + coalesce(length(actor_id), 0) + "
    "coalesce(length(team_id), 0) + length(action) + coalesce(length(target_type), 0) + "
    "coalesce(length(target_id), 0) + length(outcome) + "
    "coalesce(length(key_creator_user_id), 0) + coalesce(length(key_scope), 0))"
)
_COUNT_SIZE: Final = f"({_ROW_OVERHEAD} + length(team_id) + length(hour) + length(principal_kind) + 8)"


@dataclass(frozen=True)
class Purged:
    events: int = 0
    counters: int = 0


def stored_bytes(ctx: AppContext) -> int:
    """The audit tables' size by the measure the cap uses."""
    events = ctx.db.scalar(f"SELECT coalesce(SUM({_EVENT_SIZE}), 0) FROM audit_events")
    counters = ctx.db.scalar(f"SELECT coalesce(SUM({_COUNT_SIZE}), 0) FROM team_query_counts")
    return int(events) + int(counters)


def purge(ctx: AppContext, *, dry_run: bool = False) -> Purged:
    """Apply the retention settings: age first, then the size cap, oldest rows first."""
    s = ctx.settings
    event_cutoff = after(-s.audit_retention_days * 86400)
    hour_cutoff = after(-s.audit_counter_retention_days * 86400)[:13]
    with ctx.db.write() as conn:
        events = conn.execute("SELECT COUNT(*) FROM audit_events WHERE at < ?", (event_cutoff,)).fetchone()[0]
        counters = conn.execute("SELECT COUNT(*) FROM team_query_counts WHERE hour < ?", (hour_cutoff,)).fetchone()[0]
        if dry_run:
            return Purged(int(events), int(counters))
        conn.execute("DELETE FROM audit_events WHERE at < ?", (event_cutoff,))
        conn.execute("DELETE FROM team_query_counts WHERE hour < ?", (hour_cutoff,))
        counter_bytes = int(
            conn.execute(f"SELECT coalesce(SUM({_COUNT_SIZE}), 0) FROM team_query_counts").fetchone()[0]
        )
        # Keep the newest events whose sizes fit what the counters leave of the cap.
        keep_from = conn.execute(
            f"SELECT MIN(id) FROM (SELECT id, SUM({_EVENT_SIZE}) OVER (ORDER BY id DESC) AS total FROM audit_events) "
            "WHERE total <= ?",
            (max(s.audit_max_bytes - counter_bytes, 0),),
        ).fetchone()[0]
        if keep_from is None:
            events += conn.execute("DELETE FROM audit_events").rowcount
        else:
            events += conn.execute("DELETE FROM audit_events WHERE id < ?", (keep_from,)).rowcount
        # Only if the counters alone exceed the cap: drop their oldest hours.
        while counter_bytes > s.audit_max_bytes:
            counters += conn.execute(
                "DELETE FROM team_query_counts WHERE hour = (SELECT MIN(hour) FROM team_query_counts)"
            ).rowcount
            counter_bytes = int(
                conn.execute(f"SELECT coalesce(SUM({_COUNT_SIZE}), 0) FROM team_query_counts").fetchone()[0]
            )
    return Purged(int(events), int(counters))


def purge_if_due(ctx: AppContext) -> None:
    """Run retention at most once an hour per process, from a worker's idle time. Never raises."""
    if not ctx.audit.purge_due():
        return
    purge_quietly(ctx)


def purge_quietly(ctx: AppContext) -> None:
    try:
        purged = purge(ctx)
        if purged.events or purged.counters:
            log.info("audit retention applied", extra={"events": purged.events, "counters": purged.counters})
    except Exception as exc:
        log.warning("audit retention failed", extra={"error": type(exc).__name__})
