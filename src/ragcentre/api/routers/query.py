"""Query endpoint."""

from __future__ import annotations

from fastapi import APIRouter, Depends

from ragcentre import audit
from ragcentre.api import authz
from ragcentre.api.deps import get_ctx, get_principal
from ragcentre.api.principal import Principal
from ragcentre.context import AppContext
from ragcentre.errors import NotFound
from ragcentre.models import api
from ragcentre.retrieval.budget import budget_response
from ragcentre.retrieval.engine import query as run_query

router = APIRouter(tags=["query"])


@router.post("/corpora/{corpus_id}/query", response_model=api.QueryResponse)
def query_corpus(
    corpus_id: str,
    body: api.QueryRequest,
    ctx: AppContext = Depends(get_ctx),
    principal: Principal = Depends(get_principal),
) -> api.QueryResponse:
    team_id = authz.require_corpus(ctx, principal, corpus_id)
    if body.pipeline_id is not None:
        authz.require_pipeline(ctx, principal, body.pipeline_id)
    audit.count_query(ctx, team_id, principal.kind)
    pipeline_id = body.pipeline_id
    if pipeline_id is None:
        pipeline_id = ctx.db.scalar("SELECT active_pipeline_id FROM corpora WHERE id = ?", (corpus_id,))
        if pipeline_id is None:
            raise NotFound("This corpus has no active pipeline; pass pipeline_id explicitly.")
    result = run_query(
        ctx,
        corpus_id,
        pipeline_id,
        body.query,
        body.top_k,
        body.filter,
        body.allow_partial,
        body.debug,
        transform=body.transform,
    )
    return budget_response(api.QueryResponse.model_validate(result), body.max_chars)
