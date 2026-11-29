"""Node-run inspection and retry (section 16)."""

from __future__ import annotations

from fastapi import APIRouter, Depends

from ragcentre import audit
from ragcentre.api import authz
from ragcentre.api.capabilities import Capability
from ragcentre.api.deps import get_ctx, get_principal
from ragcentre.api.pagination import PageParams, page_params
from ragcentre.api.principal import Principal
from ragcentre.audit import Action, Actor, Target, TargetType
from ragcentre.context import AppContext
from ragcentre.models import api
from ragcentre.pipeline.status import get_pipeline, run_out, run_state

router = APIRouter(tags=["runs"])


@router.get("/node-runs", response_model=api.Page[api.NodeRun])
def list_runs(
    corpus_id: str | None = None,
    document_id: str | None = None,
    pipeline_id: str | None = None,
    status: str | None = None,
    params: PageParams = Depends(page_params),
    ctx: AppContext = Depends(get_ctx),
    principal: Principal = Depends(get_principal),
) -> api.Page[api.NodeRun]:
    if corpus_id:
        authz.require_corpus(ctx, principal, corpus_id)
    if document_id:
        authz.require_document(ctx, principal, document_id)
    if pipeline_id:
        authz.require_pipeline(ctx, principal, pipeline_id)
    # Effective "blocked" states need Python, so pull candidate rows (bounded) and filter here.
    # The page cursor is only exact for unfiltered status; acceptable for the activity view.
    # Whatever the filters, only runs of corpora in teams the caller may read are listed.
    sql = (
        "SELECT r.* FROM node_runs r JOIN corpora c ON c.id = r.corpus_id JOIN teams t ON t.id = c.team_id "
        "WHERE t.status = 'active'"
    )
    args: list[object] = []
    readable = authz.teams_with(ctx, principal, Capability.CORPUS_READ)
    if readable is not None:
        if not readable:
            return api.Page[api.NodeRun](items=[], next_cursor=None)
        sql += f" AND c.team_id IN ({', '.join('?' for _ in readable)})"
        args.extend(readable)
    if corpus_id:
        sql += " AND r.corpus_id = ?"
        args.append(corpus_id)
    if document_id:
        sql += " AND r.document_id = ?"
        args.append(document_id)
    if pipeline_id:
        pipeline = get_pipeline(ctx, pipeline_id)
        sql += " AND r.corpus_id = ? AND r.node_fp IN (SELECT node_fp FROM pipeline_nodes WHERE pipeline_id = ?)"
        args.extend([pipeline["corpus_id"], pipeline_id])
    sql += " ORDER BY r.id DESC"
    rows = ctx.db.all(sql, (*args,))
    items = [run_out(ctx, row) for row in rows if status is None or run_state(ctx, row) == status]
    start = params.offset
    page = items[start : start + params.limit]
    return api.Page[api.NodeRun](
        items=page, next_cursor=str(start + params.limit) if start + params.limit < len(items) else None
    )


@router.post("/node-runs/{run_id}/retry", response_model=api.NodeRun)
def retry_run(
    run_id: int, ctx: AppContext = Depends(get_ctx), principal: Principal = Depends(get_principal)
) -> api.NodeRun:
    """Queue a node run again. The caller's rights are settled first; the update changes only that run."""
    from ragcentre.errors import NotFound
    from ragcentre.timeutil import now_iso

    team_id = authz.require_run(ctx, principal, run_id)
    ctx.providers.check_corpus(str(ctx.db.scalar("SELECT corpus_id FROM node_runs WHERE id = ?", (run_id,))))
    with ctx.db.write() as conn:
        cur = conn.execute(
            "UPDATE node_runs SET status='pending', attempt=0, error_code=NULL, error_message=NULL, run_after=? "
            "WHERE id = ?",
            (now_iso(), run_id),
        )
        if cur.rowcount == 0:  # deleted since the check above
            raise NotFound(f"Node run {run_id} was not found.")
    audit.record(
        ctx,
        Actor.of(principal),
        Action.NODE_RUN_RETRY,
        team_id=team_id,
        target=Target(TargetType.NODE_RUN, str(run_id)),
    )
    row = ctx.db.one("SELECT * FROM node_runs WHERE id = ?", (run_id,))
    if row is None:
        raise NotFound(f"Node run {run_id} was not found.")
    return run_out(ctx, row)
