"""The multi-team story from an empty data directory, over HTTP, on a real app.

An operator sets up the first account and team, adds a second team and people with different roles, publishes
shared providers for one team, lets a team build and query, mints and uses keys, signs a person in through a
mock identity provider, reads the audit trail, disables a person and archives a team. Every step is made as
the person it is about, through the request guard, so what passes here is what a deployment does.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest

from ragcentre.accounts.oidc import BINDING_COOKIE
from ragcentre.pipeline.executors import execute
from ragcentre.queue.claims import claim_run, complete
from ragcentre.testing.mock_idp import MockIdp
from team_capture_support import CaptureServices
from test_m6_ingestion import _pipeline
from users_support import PASSWORD, Caller, Env, database_bytes, open_env

SEARCH_HOST, LEGAL_HOST = "ea.test", "eb.test"
REDIRECT = "http://testserver/v1/auth/oidc/callback"


class RoutedTransport(httpx.BaseTransport):
    """The capture hosts answer from memory; the mock identity provider on loopback is reached for real."""

    def __init__(self, fakes: CaptureServices) -> None:
        self.fake = fakes.transport()
        self.real = httpx.HTTPTransport()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        return (self.real if request.url.host == "127.0.0.1" else self.fake).handle_request(request)


def build_pipeline(embedder: str, store: str, name: str) -> dict[str, Any]:
    config = _pipeline()
    config["name"] = name
    config["nodes"][2]["provider"] = embedder
    config["nodes"][3]["provider"] = store
    return config


def drain_order(env: Env) -> list[str]:
    """Run every queued node run and return the corpus of each, in the order the queue handed them out."""
    order: list[str] = []
    for _ in range(2000):
        run = claim_run(env.ctx, "story")
        if run is None:
            return order
        order.append(run.corpus_id)
        complete(env.ctx, run, execute(env.ctx, run))
    raise AssertionError("queue did not drain")


def upload(who: Caller, corpus: str, name: str, text: str, team: str | None = None) -> Any:
    return who.post(f"/corpora/{corpus}/documents", team=team, files={"file": (name, text.encode(), "text/markdown")})


def hits(who: Caller, corpus: str, text: str) -> list[str]:
    response = who.post(f"/corpora/{corpus}/query", json={"query": text, "top_k": 5})
    assert response.status_code == 200, response.text
    return [h["document"]["filename"] for h in response.json()["results"]]


def code(response: Any) -> str:
    return str(response.json()["error"]["code"])


def sso_sign_in(env: Env, idp: MockIdp) -> Caller:
    person = env.browser(follow_redirects=False)
    start = person.get("/auth/oidc/start")
    assert start.status_code == 302, start.text
    approved = httpx.get(start.headers["location"], follow_redirects=False)
    assert approved.status_code == 302
    assert BINDING_COOKIE in person.client.cookies
    parts = urlsplit(approved.headers["location"])
    done = person.client.get(f"{parts.path}?{parts.query}")
    assert done.status_code == 302, done.text
    person.csrf = person.get("/auth/csrf").json()["token"]
    return person


def test_two_teams_from_an_empty_data_directory(tmp_path: Path) -> None:
    fakes = CaptureServices()

    def factory(**kwargs: Any) -> httpx.Client:
        return httpx.Client(transport=RoutedTransport(fakes), **kwargs)

    with (
        MockIdp(client_id="ragcentre") as idp,
        open_env(
            tmp_path,
            team_name="search",
            http_client_factory=factory,
            egress_allow=("127.0.0.1", SEARCH_HOST, LEGAL_HOST),
            oidc_issuer=idp.issuer,
            oidc_client_id="ragcentre",
            oidc_redirect_uri=REDIRECT,
            audit_denied_per_minute=1_000_000,
        ) as env,
    ):
        admin = env.admin

        # -- first run: the setup that made the admin and the first team is closed to everyone else
        closed = env.browser().post(
            "/auth/setup", json={"username": "late", "display_name": "L", "password": PASSWORD, "team_name": "x"}
        )
        assert closed.status_code == 403 and code(closed) == "setup_unavailable"
        search = next(t for t in admin.get("/teams").json()["items"] if t["slug"] == "search")
        legal = env.create_team("legal")
        sid, lid = search["id"], legal["id"]
        assert admin.get("/auth/me").json()["memberships"] == []

        # -- membership: owners add their own people; one person holds a different role in each team
        s_owner = env.onboard("s_owner", sid, "owner")
        l_owner = env.onboard("l_owner", lid, "owner")
        s_editor, s_viewer, l_editor, dual = (env.onboard(n) for n in ("s_editor", "s_viewer", "l_editor", "dual"))
        for who, owner, team, role in (
            ("s_editor", s_owner, sid, "editor"),
            ("s_viewer", s_owner, sid, "viewer"),
            ("dual", s_owner, sid, "editor"),
            ("l_editor", l_owner, lid, "editor"),
            ("dual", l_owner, lid, "viewer"),
        ):
            assert owner.put(f"/teams/{team}/members/{who}", json={"role": role}).status_code == 200
        assert s_owner.put(f"/teams/{lid}/members/s_viewer", json={"role": "viewer"}).status_code == 404
        no_team = dual.get("/corpora")
        assert no_team.status_code == 400 and code(no_team) == "team_required"
        assert dual.get("/corpora", team="search").status_code == 200

        # -- shared providers, enabled for search only
        shared_embedder = admin.post(
            "/shared-providers",
            json={
                "name": "shared-embed",
                "kind": "embedder",
                "type": "openai_compatible",
                "config": {"base_url": f"http://{SEARCH_HOST}/v1", "model": "m", "dimensions": 32},
            },
        )
        shared_store = admin.post(
            "/shared-providers",
            json={"name": "shared-store", "kind": "vector_store", "type": "sqlite_vec", "config": {}},
        )
        assert shared_embedder.status_code == shared_store.status_code == 201
        for created in (shared_embedder, shared_store):
            assert admin.put(f"/providers/{created.json()['id']}/teams/{sid}").status_code == 204
        seen = {p["name"]: p for p in s_owner.get("/providers", team="search").json()["items"]}
        assert {"shared-embed", "shared-store"} <= set(seen)
        assert SEARCH_HOST not in json.dumps(seen["shared-embed"]) and "config" not in seen["shared-embed"]
        assert not {"shared-embed", "shared-store"} & {
            p["name"] for p in l_owner.get("/providers", team="legal").json()["items"]
        }

        # -- search builds and queries; legal sees none of it
        created = s_editor.post("/corpora", team="search", json={"name": "handbook"})
        assert created.status_code == 201, created.text
        corpus_s = created.json()["id"]
        pipeline = s_editor.post(
            f"/corpora/{corpus_s}/pipelines", json=build_pipeline("shared-embed", "shared-store", "dense")
        )
        assert pipeline.status_code == 201, pipeline.text
        docs = {
            "vacation.md": "# Vacation\nSEARCHMARK employees accrue vacation days monthly.",
            "expenses.md": "# Expenses\nSEARCHMARK submit expense reports within thirty days.",
            "security.md": "# Security\nSEARCHMARK rotate passwords every ninety days.",
        }
        ids = {name: upload(s_editor, corpus_s, name, text).json()["id"] for name, text in docs.items()}
        drain_order(env)
        assert (
            s_editor.put(
                f"/corpora/{corpus_s}/active-pipeline", json={"pipeline_id": pipeline.json()["id"]}
            ).status_code
            == 200
        )
        assert hits(s_editor, corpus_s, "vacation days")[0] == "vacation.md"
        assert "expenses.md" in hits(s_viewer, corpus_s, "expense reports")
        forbidden = upload(s_viewer, corpus_s, "x.md", "# x")
        assert forbidden.status_code == 403 and code(forbidden) == "forbidden"
        original = s_viewer.get(f"/documents/{ids['vacation.md']}/content")
        assert original.status_code == 200 and b"SEARCHMARK" in original.content

        foreign = l_editor.get(f"/corpora/{corpus_s}")
        missing = l_editor.get("/corpora/does-not-exist")
        assert foreign.status_code == missing.status_code == 404
        assert foreign.json()["error"]["message"].replace(corpus_s, "ID") == missing.json()["error"]["message"].replace(
            "does-not-exist", "ID"
        )
        for method, path in (
            ("GET", f"/corpora/{corpus_s}/documents"),
            ("GET", f"/documents/{ids['vacation.md']}/content"),
            ("GET", f"/pipelines/{pipeline.json()['id']}"),
            ("POST", f"/corpora/{corpus_s}/query"),
        ):
            assert (
                l_editor.request(method, path, json={"query": "vacation"} if method == "POST" else None).status_code
                == 404
            )
        assert l_editor.get("/corpora", team="legal").json()["items"] == []
        assert l_editor.get("/corpora", team="search").status_code == 404

        corpus_l = l_editor.post("/corpora", team="legal", json={"name": "contracts"}).json()["id"]
        borrowed = l_editor.post(
            f"/corpora/{corpus_l}/pipelines", json=build_pipeline("shared-embed", "shared-store", "x")
        )
        assert borrowed.status_code in (404, 422)
        own_embedder = {
            "name": "own-embed",
            "kind": "embedder",
            "type": "openai_compatible",
            "config": {"base_url": f"http://{LEGAL_HOST}/v1", "model": "m", "dimensions": 32},
        }
        assert l_editor.post("/providers", team="legal", json=own_embedder).status_code == 403
        assert l_owner.post("/providers", team="legal", json=own_embedder).status_code == 201
        own_store = {"name": "own-store", "kind": "vector_store", "type": "sqlite_vec", "config": {}}
        assert l_owner.post("/providers", team="legal", json=own_store).status_code == 201
        pipeline_l = l_owner.post(
            f"/corpora/{corpus_l}/pipelines", json=build_pipeline("own-embed", "own-store", "dense")
        )
        assert pipeline_l.status_code == 201, pipeline_l.text

        # -- a viewer's read key stays inside the viewer's team
        minted = s_viewer.post("/keys", team="search", json={"name": "search-mcp", "scope": "read"})
        assert minted.status_code == 201 and minted.json()["expires_at"]
        assert s_viewer.post("/keys", team="search", json={"name": "full", "scope": "full"}).status_code == 403
        key = env.key(minted.json()["key"])
        assert "security.md" in hits(key, corpus_s, "rotate passwords")
        assert key.get(f"/corpora/{corpus_l}").status_code == 404
        conflict = key.get("/corpora", team="legal")
        assert conflict.status_code == 400 and code(conflict) == "team_conflict"
        assert upload(key, corpus_s, "a.md", "# a").status_code == 403

        # -- one team's backlog does not hold up another, and text only goes to the team's own endpoint
        for i in range(12):
            assert (
                upload(
                    l_owner, corpus_l, f"bulk{i}.md", f"# Bulk {i}\nLEGALMARK clause {i} indemnity terms."
                ).status_code
                == 201
            )
        assert (
            upload(s_editor, corpus_s, "during.md", "# During\nSEARCHMARK added during legal's backlog.").status_code
            == 201
        )
        order = drain_order(env)
        assert corpus_s in order[:2], f"search waited behind legal: {order[:4]}"
        assert "during.md" in hits(s_editor, corpus_s, "added during legal backlog")
        assert not any("LEGALMARK" in t for t in fakes.texts(SEARCH_HOST))
        assert not any("SEARCHMARK" in t for t in fakes.texts(LEGAL_HOST))
        same = "# Policy\nSAMECONTENT one policy sentence for both teams."
        assert upload(s_editor, corpus_s, "same.md", same).status_code == 201
        assert upload(l_owner, corpus_l, "same.md", same).status_code == 201
        drain_order(env)
        assert sum("SAMECONTENT" in t for t in fakes.texts(SEARCH_HOST)) == 1
        assert sum("SAMECONTENT" in t for t in fakes.texts(LEGAL_HOST)) == 1

        # -- audit: each team reads its own, queries are counted not recorded
        search_audit = s_owner.get(f"/teams/{sid}/audit", params={"limit": 200})
        legal_audit = l_owner.get(f"/teams/{lid}/audit", params={"limit": 200})
        assert search_audit.status_code == legal_audit.status_code == 200
        rows = search_audit.json()["items"]
        assert {"key.create", "corpus.create", "pipeline.create", "membership.set", "provider.enable"} <= {
            r["action"] for r in rows
        }
        assert all(r["team_id"] in (sid, None) for r in rows) and corpus_l not in json.dumps(rows)
        assert all(r["team_id"] == lid for r in legal_audit.json()["items"])
        assert corpus_s not in json.dumps(legal_audit.json())
        assert l_owner.get(f"/teams/{sid}/audit").status_code == 404
        assert s_editor.get(f"/teams/{sid}/audit").status_code == 403
        everything = {r["team_id"] for r in admin.get("/audit", params={"limit": 200}).json()["items"]}
        assert {sid, lid} <= everything
        counts = s_owner.get(f"/teams/{sid}/query-counts").json()["items"]
        assert sum(c["count"] for c in counts) >= 4
        assert env.ctx.db.scalar("SELECT COUNT(*) FROM audit_events WHERE action LIKE '%query%'") == 0
        stored = database_bytes(env)
        assert PASSWORD.encode() not in stored and minted.json()["key"].encode() not in stored
        assert b"added during legal backlog" not in stored

        # -- single sign-on: a group maps a person into legal; the key they mint works
        mapped = admin.patch(f"/teams/{lid}", json={"external_group": "legal-staff", "external_default_role": "editor"})
        assert mapped.status_code == 200, mapped.text
        idp.set_user(sub="idp-1", preferred_username="sso.lena", name="Lena", groups=["legal-staff"])
        lena = sso_sign_in(env, idp)
        memberships = lena.get("/auth/me").json()["memberships"]
        assert [m["role"] for m in memberships] == ["editor"]
        assert (
            env.ctx.db.scalar(
                "SELECT source FROM team_memberships WHERE team_id = ? AND role = 'editor' AND user_id = (SELECT user_id FROM user_identities WHERE subject = 'idp-1')",
                (lid,),
            )
            == "idp"
        )
        assert any(c["name"] == "contracts" for c in lena.get("/corpora", team="legal").json()["items"])
        assert lena.get(f"/corpora/{corpus_s}").status_code == 404
        lena_key = env.key(lena.post("/keys", team="legal", json={"name": "cli", "scope": "read"}).json()["key"])
        assert lena_key.get("/auth/whoami").status_code == 200

        # -- disabling a person ends their sessions and keys at once
        viewer_id = next(
            u["id"] for u in admin.get("/users", params={"limit": 100}).json()["items"] if u["username"] == "s_viewer"
        )
        assert s_viewer.get("/auth/me").status_code == 200
        assert admin.patch(f"/users/{viewer_id}", json={"status": "disabled"}).status_code == 200
        assert s_viewer.get("/auth/me").status_code == 401
        assert key.post(f"/corpora/{corpus_s}/query", json={"query": "passwords"}).status_code == 401
        assert env.browser().post("/auth/login", json={"username": "s_viewer", "password": PASSWORD}).status_code in (
            401,
            403,
        )

        # -- archiving a team closes it to everyone, and only it
        assert admin.patch(f"/teams/{lid}", json={"status": "archived"}).json()["status"] == "archived"
        for who in (l_editor, l_owner, lena, lena_key):
            closed = who.get(f"/corpora/{corpus_l}")
            assert closed.status_code == 403 and code(closed) == "team_archived"
        assert dual.get("/corpora", team="search").status_code == 200
        assert dual.get("/corpora", team="legal").status_code == 403
        assert s_editor.post(f"/corpora/{corpus_s}/query", json={"query": "vacation"}).status_code == 200
        assert admin.get(f"/corpora/{corpus_l}").status_code == 403


@pytest.mark.parametrize("path", ["/corpora", "/providers", "/keys"])
def test_a_person_in_two_teams_must_choose_one(tmp_path: Path, path: str) -> None:
    with open_env(tmp_path) as env:
        other = env.create_team("other")
        both = env.onboard("both", "root-team", "viewer")
        assert env.admin.put(f"/teams/{other['id']}/members/both", json={"role": "viewer"}).status_code == 200
        refused = both.get(path)
        assert refused.status_code == 400 and code(refused) == "team_required"
        assert both.get(path, team="other").status_code == 200
