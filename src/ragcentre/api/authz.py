"""Team ownership of stored resources: which team a resource belongs to, and who may reach it.

Every corpus-scoped id a route loads (from the path, query or body) goes through one of the
``require_*`` functions first. Each resolves the id up to its corpus and raises ``NotFound`` with the
route's own wording when the id is missing or the caller may not reach its team. The two cases are
indistinguishable by design: a caller learns nothing about another team's resources.

Today the only user is a platform administrator, so :func:`can_reach` admits every principal. Role
enforcement replaces that one function and the call sites stay as they are.
"""

from __future__ import annotations

from typing import Any, Final, Literal

from ragcentre.api.principal import Principal
from ragcentre.context import AppContext
from ragcentre.errors import NotFound, TeamRequired
from ragcentre.teams import find_team, list_teams

TEAM_HEADER: Final = "X-RAGCentre-Team-ID"
RunKind = Literal["node", "eval"]


def can_reach(principal: Principal, team_id: str) -> bool:
    """Whether the principal may act on resources of this team. Every principal passes for now."""
    return True


def _team_of(ctx: AppContext, sql: str, ref: object) -> str | None:
    team_id = ctx.db.scalar(sql, (ref,))
    return None if team_id is None else str(team_id)


def team_of_corpus(ctx: AppContext, corpus_id: str) -> str | None:
    return _team_of(ctx, "SELECT team_id FROM corpora WHERE id = ?", corpus_id)


def team_of_document(ctx: AppContext, document_id: str) -> str | None:
    return _team_of(
        ctx,
        "SELECT c.team_id FROM documents d JOIN corpora c ON c.id = d.corpus_id WHERE d.id = ?",
        document_id,
    )


def team_of_pipeline(ctx: AppContext, pipeline_id: str) -> str | None:
    return _team_of(
        ctx,
        "SELECT c.team_id FROM pipelines p JOIN corpora c ON c.id = p.corpus_id WHERE p.id = ?",
        pipeline_id,
    )


def team_of_dataset(ctx: AppContext, dataset_id: str) -> str | None:
    return _team_of(
        ctx,
        "SELECT c.team_id FROM eval_datasets d JOIN corpora c ON c.id = d.corpus_id WHERE d.id = ?",
        dataset_id,
    )


def team_of_run(ctx: AppContext, run_id: str | int, kind: RunKind = "node") -> str | None:
    """The team of a node run (an integer id) or of an evaluation run."""
    if kind == "node":
        return _team_of(
            ctx,
            "SELECT c.team_id FROM node_runs r JOIN corpora c ON c.id = r.corpus_id WHERE r.id = ?",
            run_id,
        )
    return _team_of(
        ctx,
        "SELECT c.team_id FROM eval_runs r JOIN eval_datasets d ON d.id = r.dataset_id "
        "JOIN corpora c ON c.id = d.corpus_id WHERE r.id = ?",
        run_id,
    )


def team_of_chunk(ctx: AppContext, chunk_id: str) -> str | None:
    return _team_of(
        ctx,
        "SELECT c.team_id FROM chunks k JOIN documents d ON d.id = k.document_id "
        "JOIN corpora c ON c.id = d.corpus_id WHERE k.id = ?",
        chunk_id,
    )


def _require(principal: Principal, team_id: str | None, message: str) -> str:
    if team_id is None or not can_reach(principal, team_id):
        raise NotFound(message)
    return team_id


def require_corpus(ctx: AppContext, principal: Principal, corpus_id: str, *, message: str | None = None) -> str:
    """The corpus's team id, or ``NotFound`` (with ``message``) when the corpus is missing or out of reach."""
    return _require(principal, team_of_corpus(ctx, corpus_id), message or f"Corpus {corpus_id} was not found.")


def require_document(ctx: AppContext, principal: Principal, document_id: str, *, message: str | None = None) -> str:
    return _require(principal, team_of_document(ctx, document_id), message or f"Document {document_id} was not found.")


def require_pipeline(ctx: AppContext, principal: Principal, pipeline_id: str, *, message: str | None = None) -> str:
    return _require(principal, team_of_pipeline(ctx, pipeline_id), message or f"Pipeline {pipeline_id} was not found.")


def require_dataset(ctx: AppContext, principal: Principal, dataset_id: str, *, message: str | None = None) -> str:
    return _require(principal, team_of_dataset(ctx, dataset_id), message or f"Dataset {dataset_id} was not found.")


def require_run(
    ctx: AppContext,
    principal: Principal,
    run_id: str | int,
    *,
    kind: RunKind = "node",
    message: str | None = None,
) -> str:
    default = f"Node run {run_id} was not found." if kind == "node" else f"Evaluation run {run_id} was not found."
    return _require(principal, team_of_run(ctx, run_id, kind), message or default)


def require_chunk(ctx: AppContext, principal: Principal, chunk_id: str, *, message: str | None = None) -> str:
    return _require(principal, team_of_chunk(ctx, chunk_id), message or f"Chunk {chunk_id} was not found.")


def _summary(team: dict[str, Any]) -> dict[str, str]:
    return {"id": team["id"], "slug": team["slug"], "name": team["name"]}


def resolve_team(
    ctx: AppContext, principal: Principal, selector: str | None, *, allow_none: bool = False
) -> dict[str, Any] | None:
    """The team a collection route acts for, from the ``X-RAGCentre-Team-ID`` header (an id or a slug).

    Until roles exist the header may be left out while exactly one team exists. Several teams raise
    ``team_required``, and so does none unless ``allow_none`` (a list before the first team is just
    empty). A team that does not exist is ``NotFound``.
    """
    selector = (selector or "").strip()
    if selector:
        team = find_team(ctx.db, selector)
        if team is None or not can_reach(principal, team["id"]):
            raise NotFound(f"Team {selector!r} was not found.")
        return team
    teams = list_teams(ctx.db)
    if len(teams) == 1:
        return teams[0]
    if not teams and allow_none:
        return None
    hint = f"Send the {TEAM_HEADER} header with a team id or slug (the CLI takes --team or RAGCENTRE_TEAM)."
    raise TeamRequired(
        f"Choose a team. {hint}" if teams else "No team exists yet. Create one first (ragcentre team create).",
        details={"teams": [_summary(t) for t in teams]},
    )
