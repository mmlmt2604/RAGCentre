"""What a caller may do: capabilities, and the role and key scope that grant them.

A role is read from the database on every request (never from a cookie or key), so removing or demoting a
member applies on their next call. The route policy table names the capability each route needs; the
functions here only answer which capabilities a role, a key scope or an administrator holds.
"""

from __future__ import annotations

from collections.abc import Iterable
from enum import StrEnum
from typing import Final


class Capability(StrEnum):
    CORPUS_READ = "corpus:read"  # read corpora, documents, pipelines, runs, evaluation, and download originals
    QUERY = "query"
    CORPUS_WRITE = "corpus:write"  # corpora, documents, pipelines, runs, evaluation
    PROVIDERS_READ = "providers:read"
    PROVIDERS_MANAGE = "providers:manage"
    MEMBERS_MANAGE = "members:manage"
    KEYS_MANAGE = "keys:manage"
    KEYS_OWN = "keys:own"  # a session may create, list and revoke its own team keys
    AUDIT_READ = "audit:read"
    TEAMS_MANAGE = "teams:manage"
    SHARED_PROVIDERS_MANAGE = "shared_providers:manage"
    SYSTEM_ADMIN = "system:admin"
    USERS_MANAGE = "users:manage"  # create, disable and reissue links for users
    QUOTAS_MANAGE = "quotas:manage"  # set a team's ingest concurrency and its daily token budgets
    USAGE_READ = "usage:read"  # read one's own team's usage, limits and budgets


_C = Capability
_READ: Final = frozenset({_C.CORPUS_READ, _C.QUERY})
_VIEWER: Final = _READ | {_C.KEYS_OWN, _C.PROVIDERS_READ}
_EDITOR: Final = _VIEWER | {_C.CORPUS_WRITE}
_OWNER: Final = _EDITOR | {_C.PROVIDERS_MANAGE, _C.MEMBERS_MANAGE, _C.KEYS_MANAGE, _C.AUDIT_READ, _C.USAGE_READ}

# Held only by platform administrators, never through a team role.
PLATFORM_ONLY: Final = frozenset(
    {_C.TEAMS_MANAGE, _C.SHARED_PROVIDERS_MANAGE, _C.SYSTEM_ADMIN, _C.USERS_MANAGE, _C.QUOTAS_MANAGE}
)
PLATFORM_ADMIN: Final = frozenset(Capability)

ROLE_CAPABILITIES: Final[dict[str, frozenset[Capability]]] = {"viewer": _VIEWER, "editor": _EDITOR, "owner": _OWNER}
# An API key never holds providers:manage, members:manage or keys:manage, whatever its scope.
KEY_CAPABILITIES: Final[dict[str, frozenset[Capability]]] = {"read": _READ, "full": _READ | {_C.CORPUS_WRITE}}

ROLE_RANK: Final = {"viewer": 0, "editor": 1, "owner": 2}


def highest_role(roles: Iterable[str]) -> str | None:
    """The most powerful of several roles (one per membership source), or ``None`` for no roles."""
    return max(roles, key=ROLE_RANK.__getitem__, default=None)
