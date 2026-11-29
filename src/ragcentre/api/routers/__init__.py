"""API routers, mounted under ``/v1``."""

from fastapi import APIRouter

from ragcentre.api.routers import (
    admin,
    audit,
    auth,
    corpora,
    documents,
    eval,
    keys,
    ocr,
    pipelines,
    providers,
    query,
    runs,
    teams,
    users,
)

ROUTERS: list[APIRouter] = [
    admin.router,
    audit.router,
    auth.router,
    keys.router,
    providers.router,
    teams.router,
    users.router,
    ocr.router,
    corpora.router,
    pipelines.router,
    documents.router,
    query.router,
    runs.router,
    eval.router,
]
