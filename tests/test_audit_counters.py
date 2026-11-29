"""Queries are counted per team, hour and caller kind, never logged."""

from __future__ import annotations

import pytest

from audit_support import QUERY, database_bytes, mark, rows_after, tables_text
from teams_support import World
from test_team_isolation import make_scene

pytestmark = pytest.mark.usefixtures("fresh_audit_limits")


# ---- queries are counted, not logged -----------------------------------------------------------------


def test_a_thousand_queries_make_counter_rows_and_no_audit_rows(audit_world: World) -> None:
    w = audit_world
    scene = make_scene(w, "a", run=False)
    corpus, pipeline = scene.ids["corpus_id"], scene.ids["pipeline_id"]
    body = {"query": QUERY, "pipeline_id": pipeline}
    w.ctx.db.execute("DELETE FROM team_query_counts")
    before = mark(w)
    for _ in range(700):
        assert w.call("a_viewer", "POST", f"/v1/corpora/{corpus}/query", json=body).status_code == 200
    for _ in range(300):
        assert w.call("key_a_read", "POST", f"/v1/corpora/{corpus}/query", json=body).status_code == 200
    assert rows_after(w, before) == []
    counts: dict[str, int] = {}
    for r in w.ctx.db.all("SELECT * FROM team_query_counts"):
        assert r["team_id"] == w.teams["a"]["id"] and len(r["hour"]) == 13
        counts[r["principal_kind"]] = counts.get(r["principal_kind"], 0) + r["count"]
    assert counts == {"session": 700, "key": 300}
    # a refused query is not counted
    assert w.call("b_owner", "POST", f"/v1/corpora/{corpus}/query", json=body).status_code == 404
    assert sum(r["count"] for r in w.ctx.db.all("SELECT count FROM team_query_counts")) == 1000
    assert QUERY not in tables_text(w) and QUERY.encode() not in database_bytes(w)
