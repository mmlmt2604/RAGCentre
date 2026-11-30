"""Single sign-on against a mock identity provider that speaks real HTTP on loopback.

The provider signs RS256 ID tokens; the application reaches it through its own egress-checked client, so each
test drives the same code a deployment runs: discovery, the authorization redirect, the callback, the token
exchange and ID token validation.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from ragcentre.accounts import SESSION_COOKIE
from ragcentre.accounts.oidc import BINDING_COOKIE
from ragcentre.api.app import create_app
from ragcentre.context import AppContext, open_context
from ragcentre.settings import Settings
from ragcentre.teams import create_team, update_team
from ragcentre.testing.mock_idp import MockIdp
from teams_support import add_member, audit_rows, mint_key, seed_user

REDIRECT = "http://testserver/v1/auth/oidc/callback"
FAILED = "/login?sso=failed"


@pytest.fixture(autouse=True)
def _log_sso(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="ragcentre.oidc")


@pytest.fixture
def idp() -> Iterator[MockIdp]:
    with MockIdp(client_id="ragcentre") as provider:
        yield provider


def make_ctx(tmp_path: Path, idp: MockIdp, **overrides: Any) -> AppContext:
    settings = Settings(
        data_dir=tmp_path / "data",
        workers=0,
        egress_allow=("127.0.0.1",),
        oidc_issuer=idp.issuer,
        oidc_client_id="ragcentre",
        oidc_redirect_uri=REDIRECT,
        oidc_admin_group="platform-admins",
        **overrides,
    )
    return open_context(settings)


@pytest.fixture
def sso(tmp_path: Path, idp: MockIdp) -> Iterator[AppContext]:
    context = make_ctx(tmp_path, idp)
    yield context
    context.close()


def browser(ctx: AppContext) -> TestClient:
    return TestClient(create_app(ctx), follow_redirects=False)


def start(client: TestClient, return_to: str | None = None) -> str:
    response = client.get("/v1/auth/oidc/start", params={"return_to": return_to} if return_to else None)
    assert response.status_code == 302, response.text
    return response.headers["location"]


def approve(authorize_url: str) -> str:
    """What the provider does after the person signs in: send the browser back with a code."""
    response = httpx.get(authorize_url, follow_redirects=False)
    assert response.status_code == 302
    return response.headers["location"]


def callback(client: TestClient, url: str) -> httpx.Response:
    parts = urlsplit(url)
    return client.get(f"{parts.path}?{parts.query}")


def sign_in(client: TestClient, idp: MockIdp, return_to: str | None = None) -> httpx.Response:
    return callback(client, approve(start(client, return_to)))


def user_by_name(ctx: AppContext, username: str) -> dict[str, Any] | None:
    row = ctx.db.one("SELECT * FROM users WHERE username = ?", (username,))
    return dict(row) if row else None


def memberships(ctx: AppContext, user_id: str) -> set[tuple[str, str, str]]:
    return {
        (r["team_id"], r["role"], r["source"])
        for r in ctx.db.all("SELECT team_id, role, source FROM team_memberships WHERE user_id = ?", (user_id,))
    }


def team_mapped(ctx: AppContext, name: str, group: str, role: str, *, allow_owner: bool = False) -> str:
    team = create_team(ctx.db, name)
    update_team(
        ctx.db,
        team["id"],
        {"external_group": group, "external_default_role": role, "external_allow_owner": allow_owner},
    )
    return str(team["id"])


def failed(response: httpx.Response) -> bool:
    return (
        response.status_code == 302
        and response.headers["location"] == FAILED
        and SESSION_COOKIE not in response.cookies
    )


def reason(caplog: pytest.LogCaptureFixture) -> str:
    return str([r for r in caplog.records if r.name == "ragcentre.oidc"][-1].reason)  # type: ignore[attr-defined]


def user_count(ctx: AppContext) -> int:
    return int(ctx.db.scalar("SELECT COUNT(*) FROM users"))


# ---- the flow ----------------------------------------------------------------------------------------


def test_sign_in_creates_a_user_for_the_identity_and_an_eight_hour_session(sso: AppContext, idp: MockIdp) -> None:
    idp.set_user(sub="s-1", preferred_username="Ada.Lovelace", name="Ada Lovelace", groups=[])
    client = browser(sso)
    response = sign_in(client, idp, "/corpora?x=1")
    assert response.status_code == 302 and response.headers["location"] == "/corpora?x=1"
    user = user_by_name(sso, "ada.lovelace")
    assert user is not None and user["display_name"] == "Ada Lovelace" and not user["is_platform_admin"]
    assert (
        sso.db.one("SELECT user_id FROM user_identities WHERE issuer = ? AND subject = 's-1'", (idp.issuer,))["user_id"]
        == user["id"]
    )
    session = sso.db.one("SELECT created_at, expires_at FROM user_sessions WHERE user_id = ?", (user["id"],))
    from ragcentre.timeutil import parse_iso

    assert (parse_iso(session["expires_at"]) - parse_iso(session["created_at"])).total_seconds() == pytest.approx(
        8 * 3600, abs=5
    )
    assert client.get("/v1/auth/me").json()["username"] == "ada.lovelace"
    assert "Max-Age=28800" in response.headers["set-cookie"]
    assert BINDING_COOKIE not in client.cookies
    assert any(r["action"] == "auth.login" and r["actor_id"] == user["id"] for r in audit_rows(sso))


def test_a_second_sign_in_finds_the_same_user(sso: AppContext, idp: MockIdp) -> None:
    idp.set_user(sub="s-1", preferred_username="ada", groups=[])
    sign_in(browser(sso), idp)
    idp.set_user(sub="s-1", preferred_username="renamed", groups=[])
    sign_in(browser(sso), idp)
    assert user_count(sso) == 1


def test_return_paths_that_leave_the_site_are_ignored(sso: AppContext, idp: MockIdp) -> None:
    idp.set_user(sub="s-1", groups=[])
    for hostile in ("https://evil.example/", "//evil.example/x", "/\\evil.example"):
        response = sign_in(browser(sso), idp, hostile)
        assert response.headers["location"] == "/"


def test_the_login_start_and_callback_are_public(sso: AppContext, idp: MockIdp) -> None:
    seed_user(sso, "someone")
    client = browser(sso)
    assert client.get("/v1/auth/oidc/start").status_code == 302
    assert client.get("/v1/auth/oidc/callback").status_code == 302


def test_sso_routes_are_absent_when_not_configured(tmp_path: Path) -> None:
    ctx = open_context(Settings(data_dir=tmp_path / "data", workers=0))
    try:
        client = browser(ctx)
        assert client.get("/v1/auth/oidc/start").status_code == 404
        assert client.get("/v1/auth/config").json()["sso_enabled"] is False
    finally:
        ctx.close()


# ---- ID token validation -----------------------------------------------------------------------------


def test_a_tampered_signature_is_refused(sso: AppContext, idp: MockIdp, caplog: pytest.LogCaptureFixture) -> None:
    idp.set_user(sub="s-1", groups=[])
    idp.tamper = True
    assert failed(sign_in(browser(sso), idp))
    assert reason(caplog) == "bad_id_token"
    assert user_count(sso) == 0


def test_a_token_for_another_audience_is_refused(
    sso: AppContext, idp: MockIdp, caplog: pytest.LogCaptureFixture
) -> None:
    idp.set_user(sub="s-1", groups=[])
    idp.override = {"aud": "some-other-client"}
    assert failed(sign_in(browser(sso), idp))
    assert reason(caplog) == "bad_id_token"
    assert user_count(sso) == 0


def test_an_expired_token_is_refused(sso: AppContext, idp: MockIdp, caplog: pytest.LogCaptureFixture) -> None:
    idp.set_user(sub="s-1", groups=[])
    idp.lifetime = -3600
    assert failed(sign_in(browser(sso), idp))
    assert reason(caplog) == "bad_id_token"
    assert user_count(sso) == 0


def test_a_token_from_another_issuer_is_refused(
    sso: AppContext, idp: MockIdp, caplog: pytest.LogCaptureFixture
) -> None:
    idp.set_user(sub="s-1", groups=[])
    idp.override = {"iss": "http://127.0.0.1:1"}
    assert failed(sign_in(browser(sso), idp))
    assert reason(caplog) == "bad_id_token"


def test_a_nonce_that_is_not_ours_is_refused(sso: AppContext, idp: MockIdp, caplog: pytest.LogCaptureFixture) -> None:
    idp.set_user(sub="s-1", groups=[])
    idp.override = {"nonce": "somebody-elses-nonce"}
    assert failed(sign_in(browser(sso), idp))
    assert reason(caplog) == "bad_id_token"
    assert user_count(sso) == 0


def test_a_token_without_a_subject_is_refused(sso: AppContext, idp: MockIdp, caplog: pytest.LogCaptureFixture) -> None:
    idp.set_user(preferred_username="nobody", groups=[])
    assert failed(sign_in(browser(sso), idp))
    assert reason(caplog) == "bad_id_token"


def test_an_unsigned_token_is_refused(sso: AppContext, idp: MockIdp) -> None:
    import base64
    import json

    from ragcentre.accounts.oidc import SsoFailed

    def part(value: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()

    now = int(time.time())
    forged = (
        part({"alg": "none"})
        + "."
        + part({"iss": idp.issuer, "aud": "ragcentre", "sub": "x", "exp": now + 60, "nonce": "n"})
        + "."
    )
    with pytest.raises(SsoFailed):
        sso.oidc.validate(forged, "n")


# ---- state, nonce and the browser --------------------------------------------------------------------


def test_a_callback_can_be_used_once(sso: AppContext, idp: MockIdp, caplog: pytest.LogCaptureFixture) -> None:
    idp.set_user(sub="s-1", groups=[])
    client = browser(sso)
    url = approve(start(client))
    cookie = client.cookies[BINDING_COOKIE]
    assert callback(client, url).headers["location"] == "/"
    replay = browser(sso)
    replay.cookies.set(BINDING_COOKIE, cookie, path="/")
    assert failed(callback(replay, url))
    assert reason(caplog) == "unknown_state"
    assert sso.db.scalar("SELECT COUNT(*) FROM user_sessions") == 1


def test_a_callback_from_another_browser_is_refused(
    sso: AppContext, idp: MockIdp, caplog: pytest.LogCaptureFixture
) -> None:
    idp.set_user(sub="s-1", groups=[])
    victim, attacker = browser(sso), browser(sso)
    url = approve(start(victim))
    assert failed(callback(attacker, url))
    assert reason(caplog) == "wrong_browser"
    assert sso.db.scalar("SELECT COUNT(*) FROM user_sessions") == 0
    other = browser(sso)
    start(other)
    other_cookie = other.cookies[BINDING_COOKIE]
    forged = browser(sso)
    forged.cookies.set(BINDING_COOKIE, other_cookie, path="/")
    assert failed(callback(forged, url))
    assert user_count(sso) == 0


def test_a_made_up_state_is_refused(sso: AppContext, idp: MockIdp, caplog: pytest.LogCaptureFixture) -> None:
    client = browser(sso)
    start(client)
    response = client.get("/v1/auth/oidc/callback", params={"code": "abc", "state": "never-issued"})
    assert failed(response)
    assert reason(caplog) == "unknown_state"


def test_a_provider_error_is_a_generic_failure(sso: AppContext, idp: MockIdp) -> None:
    client = browser(sso)
    start(client)
    assert failed(client.get("/v1/auth/oidc/callback", params={"error": "access_denied", "state": "x"}))


def test_the_redirect_uri_is_sent_exactly_as_configured(sso: AppContext, idp: MockIdp) -> None:
    idp.set_user(sub="s-1", groups=[])
    response = sign_in(browser(sso), idp)
    assert response.status_code == 302
    authorization = idp.authorizations[-1]
    assert authorization["redirect_uri"] == REDIRECT
    assert authorization["code_challenge_method"] == "S256" and authorization["response_type"] == "code"
    assert idp.token_forms[-1]["redirect_uri"] == REDIRECT
    assert idp.token_forms[-1]["code_verifier"]
    first = idp.token_forms[-1]["code"]
    changed = httpx.post(
        f"{idp.issuer}/token", data={**idp.token_forms[-1], "code": first, "redirect_uri": REDIRECT + "/"}
    )
    assert changed.status_code == 400


def test_a_code_without_the_matching_verifier_is_worthless(sso: AppContext, idp: MockIdp) -> None:
    client = browser(sso)
    url = approve(start(client))
    code = parse_qs(urlsplit(url).query)["code"][0]
    response = httpx.post(
        f"{idp.issuer}/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT,
            "client_id": "ragcentre",
            "code_verifier": "x" * 50,
        },
    )
    assert response.status_code == 400


# ---- who a person is ---------------------------------------------------------------------------------


def test_nobody_is_linked_by_email_or_username(sso: AppContext, idp: MockIdp) -> None:
    local = seed_user(sso, "alice")
    team = create_team(sso.db, "Alpha")["id"]
    add_member(sso, team, local, "owner")
    idp.set_user(sub="stranger", preferred_username="alice", email="alice@example.com", groups=[])
    assert sign_in(browser(sso), idp).status_code == 302
    created = sso.db.one("SELECT user_id FROM user_identities WHERE subject = 'stranger'")["user_id"]
    assert created != local
    assert sso.db.one("SELECT username FROM users WHERE id = ?", (created,))["username"] != "alice"
    assert memberships(sso, created) == set()
    assert memberships(sso, local) == {(team, "owner", "local")}
    assert sso.db.scalar("SELECT COUNT(*) FROM user_identities WHERE user_id = ?", (local,)) == 0


def test_the_same_subject_at_another_issuer_is_another_person(sso: AppContext, idp: MockIdp) -> None:
    idp.set_user(sub="s-1", preferred_username="ada", groups=[])
    sign_in(browser(sso), idp)
    sso.db.execute("UPDATE user_identities SET issuer = 'https://other.example'")
    sign_in(browser(sso), idp)
    assert user_count(sso) == 2


# ---- groups ------------------------------------------------------------------------------------------


def test_a_group_gives_an_idp_membership_and_removing_it_takes_it_away(sso: AppContext, idp: MockIdp) -> None:
    team = team_mapped(sso, "Team A", "team-a-editors", "editor")
    idp.set_user(sub="s-1", preferred_username="edna", groups=["team-a-editors"])
    sign_in(browser(sso), idp)
    user = user_by_name(sso, "edna")
    assert user is not None
    assert memberships(sso, user["id"]) == {(team, "editor", "idp")}
    idp.set_user(sub="s-1", preferred_username="edna", groups=[])
    sign_in(browser(sso), idp)
    assert memberships(sso, user["id"]) == set()
    actions = [(r["action"], r["team_id"]) for r in audit_rows(sso)]
    assert ("membership.set", team) in actions and ("membership.remove", team) in actions


def test_group_sync_never_touches_local_memberships(sso: AppContext, idp: MockIdp) -> None:
    team_a = team_mapped(sso, "Team A", "team-a-editors", "editor")
    team_b = create_team(sso.db, "Team B")["id"]
    idp.set_user(sub="s-1", preferred_username="edna", groups=["team-a-editors"])
    sign_in(browser(sso), idp)
    user = user_by_name(sso, "edna")
    assert user is not None
    add_member(sso, team_a, user["id"], "viewer", "local")
    add_member(sso, team_b, user["id"], "owner", "local")
    assert memberships(sso, user["id"]) == {
        (team_a, "editor", "idp"),
        (team_a, "viewer", "local"),
        (team_b, "owner", "local"),
    }
    idp.set_user(sub="s-1", preferred_username="edna", groups=[])
    sign_in(browser(sso), idp)
    assert memberships(sso, user["id"]) == {(team_a, "viewer", "local"), (team_b, "owner", "local")}


def test_a_local_and_an_idp_membership_for_one_user_coexist(sso: AppContext, idp: MockIdp) -> None:
    team = team_mapped(sso, "Team A", "team-a-viewers", "viewer")
    idp.set_user(sub="s-1", preferred_username="vera", groups=["team-a-viewers"])
    sign_in(browser(sso), idp)
    user = user_by_name(sso, "vera")
    assert user is not None
    add_member(sso, team, user["id"], "editor", "local")
    sign_in(browser(sso), idp)
    assert memberships(sso, user["id"]) == {(team, "viewer", "idp"), (team, "editor", "local")}
    from ragcentre.teams import list_members, memberships_of

    assert memberships_of(sso.db, user["id"])[team]["role"] == "editor"
    assert sorted(list_members(sso.db, team)[0]["sources"]) == ["idp", "local"]


def test_a_group_never_grants_owner_unless_the_team_allows_it(sso: AppContext, idp: MockIdp) -> None:
    closed = team_mapped(sso, "Closed", "closed-owners", "owner")
    open_ = team_mapped(sso, "Open", "open-owners", "owner", allow_owner=True)
    idp.set_user(sub="s-1", preferred_username="boss", groups=["closed-owners", "open-owners"])
    sign_in(browser(sso), idp)
    user = user_by_name(sso, "boss")
    assert user is not None
    assert memberships(sso, user["id"]) == {(closed, "editor", "idp"), (open_, "owner", "idp")}


def test_an_unmapped_team_or_a_team_without_a_role_gives_nothing(sso: AppContext, idp: MockIdp) -> None:
    team = create_team(sso.db, "Loose")["id"]
    update_team(sso.db, team, {"external_group": "loose-group"})
    idp.set_user(sub="s-1", preferred_username="x1x", groups=["loose-group", "no-such-group"])
    sign_in(browser(sso), idp)
    user = user_by_name(sso, "x1x")
    assert user is not None and memberships(sso, user["id"]) == set()


def test_losing_an_idp_grant_revokes_the_keys_made_in_that_team(sso: AppContext, idp: MockIdp) -> None:
    team = team_mapped(sso, "Team A", "team-a-editors", "editor")
    idp.set_user(sub="s-1", preferred_username="edna", groups=["team-a-editors"])
    sign_in(browser(sso), idp)
    user = user_by_name(sso, "edna")
    assert user is not None
    mint_key(sso, "ci", "full", team, user["id"])
    assert sso.db.scalar("SELECT COUNT(*) FROM api_keys WHERE created_by_user_id = ?", (user["id"],)) == 1
    idp.set_user(sub="s-1", preferred_username="edna", groups=[])
    sign_in(browser(sso), idp)
    assert sso.db.scalar("SELECT COUNT(*) FROM api_keys WHERE created_by_user_id = ?", (user["id"],)) == 0


def test_a_missing_groups_claim_changes_nothing_and_is_recorded(sso: AppContext, idp: MockIdp) -> None:
    team = team_mapped(sso, "Team A", "team-a-editors", "editor")
    idp.set_user(sub="s-1", preferred_username="edna", groups=["team-a-editors"])
    sign_in(browser(sso), idp)
    user = user_by_name(sso, "edna")
    assert user is not None
    idp.set_user(sub="s-1", preferred_username="edna")
    assert sign_in(browser(sso), idp).headers["location"] == "/"
    assert memberships(sso, user["id"]) == {(team, "editor", "idp")}
    rows = [r for r in audit_rows(sso) if r["action"] == "auth.groups_unavailable"]
    assert len(rows) == 1 and rows[0]["target_id"] == user["id"]


def test_the_admin_group_makes_a_platform_admin_and_losing_it_clears_it(sso: AppContext, idp: MockIdp) -> None:
    team = team_mapped(sso, "Team A", "team-a-editors", "editor")
    idp.set_user(sub="s-1", preferred_username="root", groups=["platform-admins", "team-a-editors"])
    client = browser(sso)
    sign_in(client, idp)
    user = user_by_name(sso, "root")
    assert user is not None and user["is_platform_admin"] == 1
    assert memberships(sso, user["id"]) == set()
    assert client.get("/v1/teams").status_code == 200
    idp.set_user(sub="s-1", preferred_username="root", groups=["team-a-editors"])
    old_session = client.cookies[SESSION_COOKIE]
    sign_in(browser(sso), idp)
    user = user_by_name(sso, "root")
    assert user is not None and user["is_platform_admin"] == 0
    assert memberships(sso, user["id"]) == {(team, "editor", "idp")}
    stale = browser(sso)
    stale.cookies.set(SESSION_COOKIE, old_session)
    assert stale.get("/v1/auth/me").status_code == 401


def test_the_admin_claim_missing_entirely_leaves_the_admin_alone(sso: AppContext, idp: MockIdp) -> None:
    idp.set_user(sub="s-1", preferred_username="root", groups=["platform-admins"])
    sign_in(browser(sso), idp)
    idp.set_user(sub="s-1", preferred_username="root")
    sign_in(browser(sso), idp)
    user = user_by_name(sso, "root")
    assert user is not None and user["is_platform_admin"] == 1


def test_no_group_makes_an_admin_unless_an_admin_group_is_configured(tmp_path: Path, idp: MockIdp) -> None:
    ctx = open_context(
        Settings(
            data_dir=tmp_path / "data",
            workers=0,
            egress_allow=("127.0.0.1",),
            oidc_issuer=idp.issuer,
            oidc_client_id="ragcentre",
            oidc_redirect_uri=REDIRECT,
        )
    )
    try:
        idp.set_user(sub="s-1", preferred_username="root", groups=["platform-admins", "admins"])
        sign_in(browser(ctx), idp)
        user = user_by_name(ctx, "root")
        assert user is not None and user["is_platform_admin"] == 0
    finally:
        ctx.close()


def test_without_an_admin_group_signing_in_leaves_a_hand_made_platform_admin_alone(
    tmp_path: Path, idp: MockIdp
) -> None:
    ctx = open_context(
        Settings(
            data_dir=tmp_path / "data",
            workers=0,
            egress_allow=("127.0.0.1",),
            oidc_issuer=idp.issuer,
            oidc_client_id="ragcentre",
            oidc_redirect_uri=REDIRECT,
        )
    )
    try:
        idp.set_user(sub="s-1", preferred_username="root", groups=["staff"])
        sign_in(browser(ctx), idp)
        user = user_by_name(ctx, "root")
        assert user is not None
        with ctx.db.write() as conn:
            conn.execute("UPDATE users SET is_platform_admin = 1 WHERE id = ?", (user["id"],))
        sign_in(browser(ctx), idp)
        user = user_by_name(ctx, "root")
        assert user is not None and user["is_platform_admin"] == 1
    finally:
        ctx.close()


def test_a_disabled_user_cannot_sign_in(sso: AppContext, idp: MockIdp) -> None:
    idp.set_user(sub="s-1", preferred_username="edna", groups=[])
    sign_in(browser(sso), idp)
    user = user_by_name(sso, "edna")
    assert user is not None
    sso.accounts.set_user_status(user["id"], "disabled")
    assert failed(sign_in(browser(sso), idp))


# ---- the provider is reached through the egress policy -----------------------------------------------


def test_discovery_to_a_blocked_address_is_refused(tmp_path: Path, idp: MockIdp) -> None:
    ctx = open_context(
        Settings(
            data_dir=tmp_path / "data",
            workers=0,
            oidc_issuer=idp.issuer,
            oidc_client_id="ragcentre",
            oidc_redirect_uri=REDIRECT,
        )
    )
    try:
        response = browser(ctx).get("/v1/auth/oidc/start")
        assert response.status_code == 302 and response.headers["location"] == FAILED
        assert idp.requests == []
    finally:
        ctx.close()


def test_discovery_that_names_another_issuer_is_refused(sso: AppContext, idp: MockIdp) -> None:
    sso.settings = sso.settings.with_(oidc_issuer=idp.issuer + "/")
    response = browser(sso).get("/v1/auth/oidc/start")
    assert response.headers["location"] == FAILED


# ---- passwords alongside ---------------------------------------------------------------------------


def password_user(ctx: AppContext, username: str, *, admin: bool) -> None:
    from ragcentre.accounts.passwords import hash_password

    user_id = seed_user(ctx, username, platform_admin=admin)
    ctx.db.execute(
        "INSERT INTO local_credentials (user_id, password_hash, password_changed_at) VALUES (?, ?, '2026-01-01T00:00:00Z')",
        (user_id, hash_password("correct horse battery staple")),
    )


def password_login(client: TestClient, username: str) -> int:
    return client.post(
        "/v1/auth/login", json={"username": username, "password": "correct horse battery staple"}
    ).status_code


def test_local_login_stays_on_unless_both_kinds_of_administrator_exist(tmp_path: Path, idp: MockIdp) -> None:
    ctx = make_ctx(tmp_path, idp, local_login_enabled=False)
    try:
        client = browser(ctx)
        password_user(ctx, "member", admin=False)
        password_user(ctx, "breakglass", admin=True)
        assert client.get("/v1/auth/config").json()["local_login_enabled"] is True
        assert password_login(client, "member") == 200
        idp.set_user(sub="s-1", preferred_username="root", groups=["platform-admins"])
        sign_in(browser(ctx), idp)
        config = client.get("/v1/auth/config").json()
        assert config["local_login_enabled"] is False and config["sso_enabled"] is True
        assert password_login(browser(ctx), "member") == 401
        assert password_login(browser(ctx), "breakglass") == 200
        sso_admin = user_by_name(ctx, "root")
        assert sso_admin is not None
        ctx.accounts.set_user_status(sso_admin["id"], "disabled")
        assert client.get("/v1/auth/config").json()["local_login_enabled"] is True
        assert password_login(browser(ctx), "member") == 200
    finally:
        ctx.close()


def test_password_login_is_the_default(sso: AppContext) -> None:
    password_user(sso, "member", admin=False)
    assert password_login(browser(sso), "member") == 200
