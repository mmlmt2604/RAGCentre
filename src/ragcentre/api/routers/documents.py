"""Document endpoints."""

from __future__ import annotations

import json
import mimetypes
import re
from contextlib import nullcontext
from typing import Any, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, Query, Response, UploadFile
from fastapi.responses import JSONResponse

from ragcentre import audit
from ragcentre.api import authz
from ragcentre.api.deps import get_ctx, get_principal
from ragcentre.api.pagination import PageParams, page_params
from ragcentre.api.principal import Principal
from ragcentre.audit import Action, Actor, Target, TargetType
from ragcentre.context import AppContext
from ragcentre.errors import Conflict, ErrorCode, NotFound, RagError, ValidationFailed
from ragcentre.hashing import new_id
from ragcentre.locks import document_lock
from ragcentre.models import api
from ragcentre.models.ir import normalise_ir
from ragcentre.models.metadata import validate_metadata
from ragcentre.pipeline.planner import on_document_created, on_document_deleted, on_document_replaced, reset_vector_runs
from ragcentre.pipeline.purge import release_document
from ragcentre.timeutil import now_iso

router = APIRouter(tags=["documents"])


def _mime_type(file: UploadFile) -> str:
    """The upload's MIME type. Clients such as ``curl -F file=@x.pdf`` send none, or the generic
    ``application/octet-stream``; guess from the filename (as the CLI does) so the file still
    matches a pipeline's ``application/pdf`` route."""
    declared = (file.content_type or "").split(";", 1)[0].strip().lower()
    if declared and declared != "application/octet-stream":
        return file.content_type or declared
    guessed = mimetypes.guess_type(file.filename or "")[0]
    return guessed or declared or "application/octet-stream"


def _get(ctx: AppContext, document_id: str) -> dict[str, Any]:
    row = ctx.db.one("SELECT * FROM documents WHERE id = ?", (document_id,))
    if row is None:
        raise NotFound(f"Document {document_id} was not found.")
    return dict(row)


def _out(ctx: AppContext, document_id: str) -> api.Document:
    d = _get(ctx, document_id)
    pipelines = ctx.db.all(
        "SELECT id FROM pipelines WHERE corpus_id = ? AND archived = 0 ORDER BY created_at", (d["corpus_id"],)
    )
    ingestion = []
    for pipeline in pipelines:
        pipeline_nodes = json.loads(ctx.db.scalar("SELECT resolved FROM pipelines WHERE id = ?", (pipeline["id"],)))[
            "nodes"
        ]
        states = []
        for pn in pipeline_nodes:
            run = ctx.db.one(
                "SELECT * FROM node_runs WHERE document_id = ? AND node_fp = ?",
                (document_id, pn["node_fp"]),
            )
            if run is None:
                states.append(
                    api.DocumentIngestionNode(
                        node_id=pn["node_id"], node_fp=pn["node_fp"], run_id=0, status="pending", error_code=None
                    )
                )
            else:
                effective = run["status"]
                if effective == "pending":
                    from ragcentre.pipeline.status import blocking_run

                    if blocking_run(ctx, run) is not None:
                        effective = "blocked"
                states.append(
                    api.DocumentIngestionNode(
                        node_id=pn["node_id"],
                        node_fp=pn["node_fp"],
                        run_id=run["id"],
                        status=effective,
                        error_code=run["error_code"],
                    )
                )
        state: Any
        if any(n.status == "failed" for n in states):
            state = "failed"
        elif any(n.status == "running" for n in states):
            state = "running"
        elif all(n.status == "succeeded" for n in states):
            state = "succeeded"
        else:
            state = "pending"
        ingestion.append(api.DocumentIngestion(pipeline_id=pipeline["id"], state=state, nodes=states))
    return api.Document.model_validate(
        dict(
            id=d["id"],
            corpus_id=d["corpus_id"],
            external_id=d["external_id"],
            filename=d["filename"],
            mime_type=d["mime_type"],
            size_bytes=d["size_bytes"],
            content_sha256=d["content_sha256"],
            metadata=json.loads(d["metadata"]),
            attributes=json.loads(d["attributes"]),
            revision=d["revision"],
            status=d["status"],
            ingestion=ingestion,
            created_at=d["created_at"],
            updated_at=d["updated_at"],
        )
    )


@router.post(
    "/corpora/{corpus_id}/documents",
    response_model=None,
    status_code=201,
    responses={
        200: {"model": api.Document, "description": "external_id matched an existing document"},
        201: {"model": api.Document, "description": "A new document"},
    },
)
def upload(
    corpus_id: str,
    file: UploadFile = File(...),
    metadata: str | None = Form(None),
    attributes: str | None = Form(None),
    external_id: str | None = Form(None),
    ctx: AppContext = Depends(get_ctx),
    principal: Principal = Depends(get_principal),
) -> JSONResponse:
    authz.require_corpus(ctx, principal, corpus_id)
    ctx.providers.check_corpus(corpus_id)
    content = file.file.read(ctx.settings.max_upload_bytes + 1)
    if len(content) > ctx.settings.max_upload_bytes:
        raise RagError("File is larger than the upload limit.", code=ErrorCode.PAYLOAD_TOO_LARGE, status=413)
    try:
        meta = json.loads(metadata or "{}")
        attrs = json.loads(attributes or "{}")
    except json.JSONDecodeError:
        raise ValidationFailed("metadata and attributes must be valid JSON objects.") from None
    if not isinstance(meta, dict) or not isinstance(attrs, dict):
        raise ValidationFailed("metadata and attributes must be JSON objects.")
    corpus = ctx.db.one("SELECT * FROM corpora WHERE id = ?", (corpus_id,))
    if corpus is None:
        raise NotFound(f"Corpus {corpus_id} was not found.")
    schema = json.loads(corpus["metadata_schema"])
    if metadata is not None:
        validate_metadata(meta, schema)
    doc_id = new_id()
    now = now_iso()
    # Serialize external-id upserts before acquiring the existing document's lock.
    external_lock = (
        document_lock(ctx.settings.data_dir, f"external:{corpus_id}:{external_id}")
        if external_id is not None
        else nullcontext()
    )
    with external_lock:
        existing_id = ctx.db.scalar(
            "SELECT id FROM documents WHERE corpus_id = ? AND external_id = ?", (corpus_id, external_id)
        )
        with document_lock(ctx.settings.data_dir, existing_id or doc_id), ctx.db.write() as conn:
            existing = conn.execute("SELECT * FROM documents WHERE id = ?", (existing_id,)).fetchone()
            if existing is not None and existing["status"] != "active":
                raise Conflict("Document is being deleted.")
            sha = ctx.blobs.put(content)
            if existing is not None:
                doc_id = existing["id"]
                changed_content = existing["content_sha256"] != sha
                if changed_content:
                    release_document(conn, existing)
                if changed_content or metadata is not None or attributes is not None:
                    conn.execute(
                        "UPDATE documents SET content_sha256 = ?, filename = ?, mime_type = ?, size_bytes = ?, "
                        "metadata = ?, attributes = ?, updated_at = ? WHERE id = ?",
                        (
                            sha,
                            (file.filename or "document") if changed_content else existing["filename"],
                            _mime_type(file) if changed_content else existing["mime_type"],
                            len(content),
                            json.dumps(meta) if metadata is not None else existing["metadata"],
                            json.dumps(attrs) if attributes is not None else existing["attributes"],
                            now,
                            doc_id,
                        ),
                    )
                    if changed_content:
                        on_document_replaced(conn, corpus_id, doc_id)
                    elif metadata is not None:
                        reset_vector_runs(conn, corpus_id, doc_id)
            else:
                validate_metadata(meta, schema)
                conn.execute(
                    "INSERT INTO documents (id, corpus_id, external_id, filename, mime_type, size_bytes, "
                    "content_sha256, metadata, attributes, revision, status, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 'active', ?, ?)",
                    (
                        doc_id,
                        corpus_id,
                        external_id,
                        file.filename or "document",
                        _mime_type(file),
                        len(content),
                        sha,
                        json.dumps(meta),
                        json.dumps(attrs),
                        now,
                        now,
                    ),
                )
                on_document_created(conn, corpus_id, doc_id)
            result = _out(ctx, doc_id)
    return JSONResponse(result.model_dump(mode="json"), status_code=200 if existing is not None else 201)


DocState = Literal["pending", "running", "succeeded", "failed"]

# A document's ingestion state across the live nodes of the corpus's non-archived pipelines (or of
# one pipeline): failed if any run failed; else running if any is running; else succeeded if every
# node has succeeded; else pending (blocked runs count as pending). The same rule as
# DocumentIngestion.state, applied to the union of nodes.
_STATE_SQL: dict[str, str] = {
    "failed": "f > 0",
    "running": "f = 0 AND ru > 0",
    "succeeded": "f = 0 AND ru = 0 AND s = (SELECT COUNT(*) FROM live)",
    "pending": "f = 0 AND ru = 0 AND s < (SELECT COUNT(*) FROM live)",
}


@router.get("/corpora/{corpus_id}/documents", response_model=api.Page[api.Document])
def list_documents(
    corpus_id: str,
    q: str | None = None,
    state: DocState | None = None,
    pipeline_id: str | None = None,
    params: PageParams = Depends(page_params),
    ctx: AppContext = Depends(get_ctx),
    principal: Principal = Depends(get_principal),
) -> api.Page[api.Document]:
    """Active documents, newest first. ``q`` matches the filename or external id (case-insensitive);
    ``state`` filters by ingestion state, across all non-archived pipelines or only ``pipeline_id``."""
    authz.require_corpus(ctx, principal, corpus_id)
    if pipeline_id is not None:
        authz.require_pipeline(
            ctx, principal, pipeline_id, message=f"Pipeline {pipeline_id} was not found in this corpus."
        )
    live_sql = (
        "SELECT DISTINCT pn.node_fp AS fp FROM pipeline_nodes pn JOIN pipelines p ON p.id = pn.pipeline_id "
        "WHERE p.corpus_id = ? AND p.archived = 0"
    )
    args: list[Any] = [corpus_id]
    if pipeline_id is not None:
        if ctx.db.one("SELECT id FROM pipelines WHERE id = ? AND corpus_id = ?", (pipeline_id, corpus_id)) is None:
            raise NotFound(f"Pipeline {pipeline_id} was not found in this corpus.")
        live_sql += " AND p.id = ?"
        args.append(pipeline_id)
    where = "d.corpus_id = ? AND d.status = 'active'"
    args.append(corpus_id)
    if q:
        where += (
            " AND (instr(lower(d.filename), lower(?)) > 0 OR instr(lower(COALESCE(d.external_id, '')), lower(?)) > 0)"
        )
        args += [q, q]
    sql = (
        f"WITH live(fp) AS ({live_sql}), agg AS ("
        "SELECT d.id, d.created_at, "
        "COALESCE(SUM(r.status = 'failed'), 0) AS f, COALESCE(SUM(r.status = 'running'), 0) AS ru, "
        "COALESCE(SUM(r.status = 'succeeded'), 0) AS s "
        "FROM documents d LEFT JOIN node_runs r ON r.document_id = d.id AND r.node_fp IN (SELECT fp FROM live) "
        f"WHERE {where} GROUP BY d.id) "
        f"SELECT id FROM agg {'WHERE ' + _STATE_SQL[state] if state else ''} ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?"
    )
    rows = ctx.db.all(sql, (*args, params.limit + 1, params.offset))
    items = [_out(ctx, r["id"]) for r in rows[: params.limit]]
    return api.Page[api.Document](
        items=items, next_cursor=str(params.offset + params.limit) if len(rows) > params.limit else None
    )


@router.get("/documents/{document_id}", response_model=api.Document)
def get_document(
    document_id: str, ctx: AppContext = Depends(get_ctx), principal: Principal = Depends(get_principal)
) -> api.Document:
    authz.require_document(ctx, principal, document_id)
    return _out(ctx, document_id)


@router.patch("/documents/{document_id}", response_model=api.Document)
def patch_document(
    document_id: str,
    body: api.DocumentPatch,
    ctx: AppContext = Depends(get_ctx),
    principal: Principal = Depends(get_principal),
) -> api.Document:
    authz.require_document(ctx, principal, document_id)
    with document_lock(ctx.settings.data_dir, document_id), ctx.db.write() as conn:
        d = _get(ctx, document_id)
        if d["status"] != "active":
            raise Conflict("Document is being deleted.")
        if body.metadata is not None:
            schema = json.loads(ctx.db.scalar("SELECT metadata_schema FROM corpora WHERE id = ?", (d["corpus_id"],)))
            validate_metadata(body.metadata, schema)
            conn.execute(
                "UPDATE documents SET metadata = ?, updated_at = ? WHERE id = ?",
                (json.dumps(body.metadata), now_iso(), document_id),
            )
            reset_vector_runs(conn, d["corpus_id"], document_id)
        if body.attributes is not None:
            conn.execute(
                "UPDATE documents SET attributes = ?, updated_at = ? WHERE id = ?",
                (json.dumps(body.attributes), now_iso(), document_id),
            )
        return _out(ctx, document_id)


@router.delete("/documents/{document_id}", status_code=202)
def delete_document(
    document_id: str, ctx: AppContext = Depends(get_ctx), principal: Principal = Depends(get_principal)
) -> api.Document:
    team_id = authz.require_document(ctx, principal, document_id)
    _get(ctx, document_id)
    with document_lock(ctx.settings.data_dir, document_id), ctx.db.write() as conn:
        on_document_deleted(conn, document_id)
        result = _out(ctx, document_id)
    audit.record(
        ctx,
        Actor.of(principal),
        Action.DOCUMENT_DELETE,
        team_id=team_id,
        target=Target(TargetType.DOCUMENT, document_id),
    )
    return result


@router.put("/documents/{document_id}/content", response_model=api.Document)
def replace_content(
    document_id: str,
    file: UploadFile = File(...),
    ctx: AppContext = Depends(get_ctx),
    principal: Principal = Depends(get_principal),
) -> api.Document:
    authz.require_document(ctx, principal, document_id)
    ctx.providers.check_corpus(_get(ctx, document_id)["corpus_id"])
    content = file.file.read(ctx.settings.max_upload_bytes + 1)
    if len(content) > ctx.settings.max_upload_bytes:
        raise RagError("File exceeds the upload limit.", code=ErrorCode.PAYLOAD_TOO_LARGE, status=413)
    with document_lock(ctx.settings.data_dir, document_id), ctx.db.write() as conn:
        doc = _get(ctx, document_id)
        if doc["status"] != "active":
            raise Conflict("Document is being deleted.")
        sha = ctx.blobs.put(content)
        if doc["content_sha256"] != sha:
            release_document(conn, doc)
            conn.execute(
                "UPDATE documents SET content_sha256 = ?, filename = ?, mime_type = ?, size_bytes = ? WHERE id = ?",
                (
                    sha,
                    file.filename or "document",
                    _mime_type(file),
                    len(content),
                    document_id,
                ),
            )
            on_document_replaced(conn, doc["corpus_id"], document_id)
    return _out(ctx, document_id)


@router.get("/documents/{document_id}/content")
def get_content(
    document_id: str, ctx: AppContext = Depends(get_ctx), principal: Principal = Depends(get_principal)
) -> Response:
    authz.require_document(ctx, principal, document_id)
    with document_lock(ctx.settings.data_dir, document_id):
        d = _get(ctx, document_id)
        if d["status"] != "active":
            raise NotFound(f"Document {document_id} was not found.")
        content = ctx.blobs.get(d["content_sha256"])
    mime = d["mime_type"]
    if not re.fullmatch(r"[a-zA-Z0-9!#$&^_.+-]+/[a-zA-Z0-9!#$&^_.+-]+", mime):
        mime = "application/octet-stream"
    filename = re.sub(r"[\x00-\x1f\x7f]", "", d["filename"].replace(chr(92), "/").rsplit("/", 1)[-1])
    if filename in {"", ".", ".."}:
        filename = "document"
    return Response(
        content=content,
        media_type=mime,
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename, safe='')}"},
    )


def _document_pipeline(ctx: AppContext, document_id: str, pipeline_id: str) -> Any:
    doc = _get(ctx, document_id)
    if doc["status"] != "active":
        raise NotFound(f"Document {document_id} was not found.")
    pipeline = ctx.db.one("SELECT * FROM pipelines WHERE id = ? AND corpus_id = ?", (pipeline_id, doc["corpus_id"]))
    if pipeline is None:
        raise NotFound(f"Pipeline {pipeline_id} was not found in this corpus.")
    return pipeline


@router.get("/documents/{document_id}/parsed")
def get_parsed(
    document_id: str,
    pipeline_id: str,
    ctx: AppContext = Depends(get_ctx),
    principal: Principal = Depends(get_principal),
) -> Any:
    authz.require_document(ctx, principal, document_id)
    authz.require_pipeline(ctx, principal, pipeline_id, message=f"Pipeline {pipeline_id} was not found in this corpus.")
    with document_lock(ctx.settings.data_dir, document_id), ctx.db.read():
        pipeline = _document_pipeline(ctx, document_id, pipeline_id)
        nodes = json.loads(pipeline["resolved"])["nodes"]
        parse_node = next((n for n in nodes if n["type"] == "parse"), None)
        if parse_node is None:
            raise NotFound("Pipeline has no parse node.")
        run = ctx.db.one(
            "SELECT r.* FROM node_runs r JOIN documents d ON d.id = r.document_id "
            "WHERE d.id = ? AND r.node_fp = ? AND r.doc_revision = d.revision",
            (document_id, parse_node["node_fp"]),
        )
        if run is None or run["status"] != "succeeded":
            raise NotFound("The parse run has not succeeded for this document.")
        from ragcentre.pipeline.executors import _parse_blob

        data = _parse_blob(ctx, parse_node["node_fp"], document_id)
        ir = normalise_ir(data)
        out = ir.model_dump(mode="json")
        for page in out.get("pages", []):
            page.pop("image", None)
        return out


def _text_stage(pipeline: Any, node_id: str | None = None) -> tuple[str, str | None]:
    """Use the same chunk/enrichment selection for chunk lists and outlines."""
    resolved = json.loads(pipeline["resolved"])
    text_nodes = [n for n in resolved["nodes"] if n["type"] in ("chunk", "enrich")]
    if node_id:
        text_node = next((n for n in text_nodes if n["node_id"] == node_id), None)
    else:
        enrich = (resolved.get("retrieval_runtime") or {}).get("enrich")
        chunks = [n for n in text_nodes if n["type"] == "chunk"]
        text_node = (
            next((n for n in text_nodes if n["node_id"] == enrich["node_id"]), None)
            if enrich is not None
            else chunks[0]
            if len(chunks) == 1
            else None
        )
    if text_node is None:
        raise ValidationFailed("Choose a chunk or enrich node, or a pipeline with exactly one chunk node.")
    if text_node["type"] == "enrich":
        return text_node["runtime"]["chunk_fp"], text_node["node_fp"]
    return text_node["node_fp"], None


def _chunk_out(row: dict[str, Any]) -> api.Chunk:
    return api.Chunk(
        id=row["id"],
        document_id=row["document_id"],
        ordinal=row["ordinal"],
        text=row["text"],
        context=row["context"],
        enrichment=row.get("enrichment") or None,
        page_start=row["page_start"],
        page_end=row["page_end"],
        heading_path=json.loads(row["heading_path"]),
        block_ids=json.loads(row["block_ids"]),
        char_count=len(row["text"]),
    )


@router.get("/chunks/{chunk_id}", response_model=api.ChunkWindow)
def get_chunk(
    chunk_id: str,
    before: int = Query(default=0, ge=0, le=10),
    after: int = Query(default=0, ge=0, le=10),
    ctx: AppContext = Depends(get_ctx),
    principal: Principal = Depends(get_principal),
) -> api.ChunkWindow:
    """Read a current chunk and bounded neighbours from its own document and chunk stage.

    Retained stages remain readable even when their pipeline is inactive, until garbage collection.
    Chunk IDs identify stage/document/ordinal, not a revision snapshot. Without a pipeline selection,
    enrichment is null: several enrich stages can share the same underlying chunk ID.
    """
    authz.require_chunk(ctx, principal, chunk_id)
    document_id = ctx.db.scalar("SELECT document_id FROM chunks WHERE id = ?", (chunk_id,))
    if document_id is None:
        raise NotFound(f"Chunk {chunk_id} was not found.")
    with document_lock(ctx.settings.data_dir, document_id), ctx.db.read():
        doc = _get(ctx, document_id)
        chunk = ctx.db.one(
            "SELECT * FROM chunks WHERE id = ? AND document_id = ? AND doc_revision = ?",
            (chunk_id, document_id, doc["revision"]),
        )
        if doc["status"] != "active" or chunk is None:
            raise NotFound(f"Chunk {chunk_id} was not found.")
        scope = (document_id, chunk["chunk_node_fp"], doc["revision"], chunk["ordinal"])
        earlier = ctx.db.all(
            "SELECT * FROM chunks WHERE document_id = ? AND chunk_node_fp = ? AND doc_revision = ? "
            "AND ordinal < ? ORDER BY ordinal DESC LIMIT ?",
            (*scope, before),
        )
        later = ctx.db.all(
            "SELECT * FROM chunks WHERE document_id = ? AND chunk_node_fp = ? AND doc_revision = ? "
            "AND ordinal > ? ORDER BY ordinal LIMIT ?",
            (*scope, after),
        )
        return api.ChunkWindow(
            chunk=_chunk_out(dict(chunk)),
            before=[_chunk_out(dict(r)) for r in reversed(earlier)],
            after=[_chunk_out(dict(r)) for r in later],
            document=api.WindowDocument(
                id=document_id,
                corpus_id=doc["corpus_id"],
                filename=doc["filename"],
                external_id=doc["external_id"],
                metadata=json.loads(doc["metadata"]),
                attributes=json.loads(doc["attributes"]),
            ),
        )


@router.get("/documents/{document_id}/outline", response_model=api.DocumentOutline)
def get_outline(
    document_id: str,
    pipeline_id: str | None = None,
    ctx: AppContext = Depends(get_ctx),
    principal: Principal = Depends(get_principal),
) -> api.DocumentOutline:
    """Summarize the selected current chunk stage without reading chunk bodies.

    Defaults to the corpus's active pipeline. A selected pipeline with no current chunks returns
    zero chunks/sections; no active pipeline returns 404. Ambiguous text stages require a pipeline
    with an unambiguous retrieval selection (422, as for the chunk list). Consecutive headings form
    sections. Headingless runs split on page-range changes and at ten chunks. At most 200 sections
    are returned, while chunk_count always counts the full stage. page_count is null: the current
    metadata does not record a reliable source-page total (chunks can omit blank/trailing pages).
    Section page ranges remain available without loading the parsed document body.
    """
    authz.require_document(ctx, principal, document_id)
    if pipeline_id is not None:
        authz.require_pipeline(
            ctx, principal, pipeline_id, message=f"Pipeline {pipeline_id} was not found in this corpus."
        )
    with document_lock(ctx.settings.data_dir, document_id), ctx.db.read():
        doc = _get(ctx, document_id)
        if doc["status"] != "active":
            raise NotFound(f"Document {document_id} was not found.")
        if pipeline_id is None:
            pipeline_id = ctx.db.scalar("SELECT active_pipeline_id FROM corpora WHERE id = ?", (doc["corpus_id"],))
            if pipeline_id is None:
                raise NotFound("This corpus has no active pipeline; pass pipeline_id explicitly.")
        pipeline = _document_pipeline(ctx, document_id, pipeline_id)
        chunk_fp, _ = _text_stage(pipeline)
        scope = (document_id, chunk_fp, doc["revision"])
        chunk_count = ctx.db.scalar(
            "SELECT COUNT(*) FROM chunks WHERE document_id = ? AND chunk_node_fp = ? AND doc_revision = ?",
            scope,
        )
        sections = ctx.db.all(
            "WITH selected AS ("
            " SELECT id, ordinal, json(heading_path) AS heading_path, page_start, page_end FROM chunks "
            " WHERE document_id = ? AND chunk_node_fp = ? AND doc_revision = ?"
            "), previous AS ("
            " SELECT *, LAG(heading_path) OVER w AS prev_heading, LAG(page_start) OVER w AS prev_start,"
            " LAG(page_end) OVER w AS prev_end FROM selected WINDOW w AS (ORDER BY ordinal)"
            "), runs AS ("
            " SELECT *, SUM(CASE WHEN heading_path = prev_heading AND (heading_path != '[]' OR "
            " (page_start IS prev_start AND page_end IS prev_end)) THEN 0 ELSE 1 END)"
            " OVER (ORDER BY ordinal) AS run FROM previous"
            "), numbered AS ("
            " SELECT *, ROW_NUMBER() OVER (PARTITION BY run ORDER BY ordinal) AS n FROM runs"
            "), grouped AS ("
            " SELECT heading_path, MIN(ordinal) AS first_ordinal, MIN(page_start) AS page_start,"
            " MAX(page_end) AS page_end, COUNT(*) AS chunk_count FROM numbered"
            " GROUP BY run, CASE WHEN heading_path = '[]' THEN (n - 1) / 10 ELSE 0 END"
            ") SELECT g.*, s.id AS first_chunk_id FROM grouped g JOIN selected s ON s.ordinal = g.first_ordinal"
            " ORDER BY g.first_ordinal LIMIT 201",
            scope,
        )
        return api.DocumentOutline(
            document=_out(ctx, document_id),
            chunk_count=chunk_count,
            page_count=None,
            sections=[
                api.OutlineSection(
                    heading_path=json.loads(r["heading_path"]),
                    first_chunk_id=r["first_chunk_id"],
                    page_start=r["page_start"],
                    page_end=r["page_end"],
                    chunk_count=r["chunk_count"],
                )
                for r in sections[:200]
            ],
            truncated=len(sections) > 200,
        )


@router.get("/documents/{document_id}/chunks", response_model=list[api.Chunk])
def get_chunks(
    document_id: str,
    pipeline_id: str,
    node_id: str | None = None,
    ctx: AppContext = Depends(get_ctx),
    principal: Principal = Depends(get_principal),
) -> list[api.Chunk]:
    authz.require_document(ctx, principal, document_id)
    authz.require_pipeline(ctx, principal, pipeline_id, message=f"Pipeline {pipeline_id} was not found in this corpus.")
    with document_lock(ctx.settings.data_dir, document_id), ctx.db.read():
        pipeline = _document_pipeline(ctx, document_id, pipeline_id)
        chunk_fp, enrich_fp = _text_stage(pipeline, node_id)
        rows = ctx.db.all(
            "SELECT c.*, e.enrichment AS enrichment FROM chunks c JOIN documents d ON d.id = c.document_id "
            "LEFT JOIN chunk_enrichments e ON e.enrich_node_fp = ? AND e.chunk_id = c.id "
            "AND e.doc_revision = c.doc_revision "
            "WHERE d.id = ? AND c.chunk_node_fp = ? AND c.doc_revision = d.revision ORDER BY c.ordinal",
            (enrich_fp, document_id, chunk_fp),
        )
        return [_chunk_out(dict(r)) for r in rows]
