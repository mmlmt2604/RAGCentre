"""How each provider type reaches its destination, and who may own a provider of that type.

Providers on ``checked_http`` connect through ``ragcentre.providers.egress`` and are checked at
connect time against the egress policy. ``native_remote`` types open their own connections
through a vendor client library (pool, reconnect, discovery, cluster topology), where that check
cannot be applied. They are usable only as platform-published shared providers, which are
operator-trusted configuration. A type that is not in the table counts as ``native_remote``, so a
new provider type is closed to teams until someone classifies it.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import Any


class Transport(StrEnum):
    CHECKED_HTTP = "checked_http"  # every connection goes through egress.checked_http_client
    LOCAL_STORE = "local_store"  # a file store under data/stores; no network
    BUILTIN = "builtin"  # runs in process; no network
    NATIVE_REMOTE = "native_remote"  # a client library dials the destination itself


T = Transport
TRANSPORTS: Mapping[tuple[str, str], Transport] = {
    ("parser", "builtin_text"): T.BUILTIN,
    ("parser", "http"): T.CHECKED_HTTP,
    ("chunker", "http"): T.CHECKED_HTTP,
    ("embedder", "builtin_hash"): T.BUILTIN,
    ("embedder", "openai_compatible"): T.CHECKED_HTTP,
    ("reranker", "http"): T.CHECKED_HTTP,
    ("llm", "openai_compatible"): T.CHECKED_HTTP,
    ("vector_store", "http"): T.CHECKED_HTTP,
    ("vector_store", "sqlite_vec"): T.LOCAL_STORE,
    # Local only in its default mode. The ``http`` and ``cloud`` modes use Chroma's own client.
    ("vector_store", "chroma"): T.LOCAL_STORE,
    ("vector_store", "qdrant"): T.NATIVE_REMOTE,
    ("vector_store", "pgvector"): T.NATIVE_REMOTE,
    ("vector_store", "lancedb"): T.NATIVE_REMOTE,
    ("vector_store", "redis"): T.NATIVE_REMOTE,
    ("vector_store", "weaviate"): T.NATIVE_REMOTE,
    ("vector_store", "elasticsearch"): T.NATIVE_REMOTE,
    ("vector_store", "opensearch"): T.NATIVE_REMOTE,
    ("vector_store", "milvus"): T.NATIVE_REMOTE,
    ("vector_store", "pinecone"): T.NATIVE_REMOTE,
    ("vector_store", "mongodb"): T.NATIVE_REMOTE,
}

# A local type that turns into a remote one when this config field is not its local value.
_LOCAL_ONLY_FIELDS: Mapping[tuple[str, str], tuple[str, str]] = {("vector_store", "chroma"): ("mode", "local")}

NATIVE_REMOTE_MESSAGE = (
    "{label} is available only as a platform-published shared provider. "
    "Ask an administrator to publish it and enable it for your team."
)


def transport_of(kind: str, type_: str, config: Mapping[str, Any] | None = None) -> Transport:
    """The transport a provider of this type and configuration would use. Unknown types fail closed."""
    transport = TRANSPORTS.get((kind, type_), T.NATIVE_REMOTE)
    local_only = _LOCAL_ONLY_FIELDS.get((kind, type_))
    if local_only is not None and transport is T.LOCAL_STORE:
        field, value = local_only
        if (config or {}).get(field, value) != value:
            return T.NATIVE_REMOTE
    return transport


def team_may_own(kind: str, type_: str, config: Mapping[str, Any] | None = None) -> bool:
    return transport_of(kind, type_, config) is not T.NATIVE_REMOTE


def team_config_limits(kind: str, type_: str) -> dict[str, list[str]]:
    """Config fields a team-owned provider must keep at their local value, for the UI."""
    local_only = _LOCAL_ONLY_FIELDS.get((kind, type_))
    return {} if local_only is None else {local_only[0]: [local_only[1]]}


def native_remote_message(label: str) -> str:
    return NATIVE_REMOTE_MESSAGE.format(label=label)
