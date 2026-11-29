"""Environment-driven settings (IMPLEMENTATION_PLAN.md section 17)."""

from __future__ import annotations

import ipaddress
import os
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path


def _int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from exc


def _positive(env: Mapping[str, str], name: str, default: int) -> int:
    value = _int(env, name, default)
    if value < 1:
        raise ValueError(f"{name} must be at least 1, got {value}")
    return value


def _flag(env: Mapping[str, str], name: str) -> bool:
    return env.get(name, "").strip().lower() in ("1", "true", "yes")


def _opt(env: Mapping[str, str], name: str) -> str | None:
    raw = env.get(name)
    return raw if raw else None


@dataclass(frozen=True)
class Settings:
    data_dir: Path = Path("./data")
    host: str = "127.0.0.1"
    port: int = 8700
    workers: int = 4
    secret_key: str | None = None
    max_upload_mb: int = 200
    max_attempts: int = 5
    log_level: str = "INFO"
    # OCR shims: where to look for them, and how often to re-test a working one while a UI watches.
    discovery_urls: str = "auto"
    ocr_recheck_seconds: int = 600
    # Queue timings. Not environment settings in the plan; tests shorten them.
    lease_seconds: float = 60.0
    heartbeat_seconds: float = 15.0
    idle_sleep_seconds: float = 0.5
    max_idle_sleep_seconds: float = 2.0
    shutdown_grace_seconds: float = 30.0
    secret_env_prefixes: tuple[str, ...] = ("RAGCENTRE_PROVIDER_",)
    egress_allow: tuple[str, ...] = ()
    # Allow first-run account setup from a non-loopback bind. Off by default so an exposed host is
    # never claimed by whoever visits it first.
    allow_remote_setup: bool = False
    # Audit log retention and volume. Rows older than ``audit_retention_days`` and counters older than
    # ``audit_counter_retention_days`` are purged by garbage collection, then the oldest rows go until the
    # audit tables fit ``audit_max_bytes``. A principal's denied calls are recorded at most
    # ``audit_denied_per_minute`` times a minute, so a client probing the API cannot fill the database.
    audit_retention_days: int = 180
    audit_counter_retention_days: int = 365
    audit_max_bytes: int = 1024 * 1024 * 1024
    audit_denied_per_minute: int = 30
    # Local browser sessions end after ``session_idle_seconds`` without a request (checked to the minute, since
    # the last-seen time is written at most once a minute) and after ``session_absolute_seconds`` whatever
    # the activity. A setup link works for ``setup_link_hours`` after it is issued.
    session_idle_seconds: int = 8 * 3600
    session_absolute_seconds: int = 7 * 24 * 3600
    setup_link_hours: int = 72
    # Addresses or networks of reverse proxies whose X-Forwarded-For and X-Forwarded-Proto headers are believed.
    # Empty (the default) trusts nothing: the client is the socket peer. ``cookie_secure`` marks the session
    # cookie Secure even when the request arrives over plain HTTP (a proxy that terminates TLS).
    trusted_proxies: tuple[str, ...] = ()
    cookie_secure: bool = False
    # How many node runs one team may have running at once, for a team a platform administrator has not given
    # its own cap. ``None`` is no cap, so a deployment with one team uses every worker as before; claims still
    # rotate between teams, oldest claim first.
    team_ingest_concurrency: int | None = None

    def __post_init__(self) -> None:
        for entry in self.trusted_proxies:
            try:
                ipaddress.ip_network(entry, strict=False)
            except ValueError:
                raise ValueError(f"RAGCENTRE_TRUSTED_PROXIES: {entry!r} is not an IP address or network") from None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        e = os.environ if env is None else env
        return cls(
            data_dir=Path(e.get("RAGCENTRE_DATA_DIR") or "./data"),
            host=e.get("RAGCENTRE_HOST") or "127.0.0.1",
            port=_int(e, "RAGCENTRE_PORT", 8700),
            workers=_int(e, "RAGCENTRE_WORKERS", 4),
            secret_key=_opt(e, "RAGCENTRE_SECRET_KEY"),
            secret_env_prefixes=tuple(
                part.strip()
                for part in e.get("RAGCENTRE_SECRET_ENV_PREFIXES", "RAGCENTRE_PROVIDER_").split(",")
                if part.strip()
            ),
            egress_allow=tuple(
                part.strip().lower().rstrip(".")
                for part in e.get("RAGCENTRE_EGRESS_ALLOW", "").split(",")
                if part.strip()
            ),
            allow_remote_setup=_flag(e, "RAGCENTRE_ALLOW_REMOTE_SETUP"),
            audit_retention_days=_int(e, "RAGCENTRE_AUDIT_RETENTION_DAYS", 180),
            audit_counter_retention_days=_int(e, "RAGCENTRE_AUDIT_COUNTER_RETENTION_DAYS", 365),
            audit_max_bytes=_int(e, "RAGCENTRE_AUDIT_MAX_MB", 1024) * 1024 * 1024,
            audit_denied_per_minute=_int(e, "RAGCENTRE_AUDIT_DENIED_PER_MINUTE", 30),
            session_idle_seconds=_positive(e, "RAGCENTRE_SESSION_IDLE_SECONDS", 8 * 3600),
            session_absolute_seconds=_positive(e, "RAGCENTRE_SESSION_ABSOLUTE_SECONDS", 7 * 24 * 3600),
            setup_link_hours=_positive(e, "RAGCENTRE_SETUP_LINK_HOURS", 72),
            trusted_proxies=tuple(
                part.strip() for part in e.get("RAGCENTRE_TRUSTED_PROXIES", "").split(",") if part.strip()
            ),
            cookie_secure=_flag(e, "RAGCENTRE_COOKIE_SECURE"),
            team_ingest_concurrency=(
                _positive(e, "RAGCENTRE_TEAM_INGEST_CONCURRENCY", 1)
                if _opt(e, "RAGCENTRE_TEAM_INGEST_CONCURRENCY")
                else None
            ),
            max_upload_mb=_int(e, "RAGCENTRE_MAX_UPLOAD_MB", 200),
            max_attempts=_int(e, "RAGCENTRE_MAX_ATTEMPTS", 5),
            discovery_urls=e.get("RAGCENTRE_DISCOVERY_URLS") or "auto",
            ocr_recheck_seconds=_int(e, "RAGCENTRE_OCR_RECHECK_SECONDS", 600),
            log_level=(e.get("RAGCENTRE_LOG_LEVEL") or "INFO").upper(),
        )

    def with_(self, **changes: object) -> Settings:
        return replace(self, **changes)  # type: ignore[arg-type]

    @property
    def db_path(self) -> Path:
        return self.data_dir / "ragcentre.db"

    @property
    def cache_path(self) -> Path:
        return self.data_dir / "cache.db"

    @property
    def vectors_path(self) -> Path:
        return self.data_dir / "vectors.db"

    @property
    def blobs_dir(self) -> Path:
        return self.data_dir / "blobs"

    @property
    def max_upload_bytes(self) -> int:
        return self.max_upload_mb * 1024 * 1024
