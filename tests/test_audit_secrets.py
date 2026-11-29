"""No credential, query text or content reaches an audit table or the database file through an audit row."""

from __future__ import annotations

import pytest

from audit_support import DOCUMENT_TEXT, PASSWORD, PROVIDER_SECRET, QUERY, database_bytes, tables_text
from teams_support import World
from test_team_isolation import make_scene

pytestmark = pytest.mark.usefixtures("fresh_audit_limits")


def test_no_canary_reaches_any_audit_cell_or_the_database_file(audit_world: World) -> None:
    w = audit_world
    scene = make_scene(w, "a", run=False)
    corpus = scene.ids["corpus_id"]
    key = w.call("a_owner", "POST", "/v1/keys", team="a", json={"name": "canary", "scope": "read"}).json()["key"]
    up = w.call("a_editor", "POST", f"/v1/corpora/{corpus}/documents",
                files={"file": (f"{DOCUMENT_TEXT[:20]}.md", DOCUMENT_TEXT.encode(), "text/markdown")})  # fmt: skip
    assert up.status_code == 201
    w.call("a_editor", "DELETE", f"/v1/documents/{up.json()['id']}")
    w.call("a_viewer", "PATCH", f"/v1/corpora/{corpus}", json={"name": QUERY})  # a refused call with text in it
    w.call(
        "a_viewer",
        "POST",
        f"/v1/corpora/{corpus}/query",
        json={"query": QUERY, "pipeline_id": scene.ids["pipeline_id"]},
    )
    w.client.get("/v1/corpora", headers={"Authorization": f"Bearer {key}x"})
    text = tables_text(w)
    for canary in (key, QUERY, DOCUMENT_TEXT, "canary-document", PASSWORD, PROVIDER_SECRET):
        assert canary not in text, canary
    stored = database_bytes(w)
    for canary in (key, QUERY, PASSWORD, PROVIDER_SECRET):
        assert canary.encode() not in stored, canary
