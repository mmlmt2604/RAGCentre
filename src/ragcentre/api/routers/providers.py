"""Provider types, providers, secrets and the provider test action (sections 8, 15, 16)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Response

from ragcentre import audit
from ragcentre.api import authz
from ragcentre.api.capabilities import Capability
from ragcentre.api.deps import get_ctx, get_principal, get_team
from ragcentre.api.pagination import PageParams, page_params
from ragcentre.api.principal import Principal
from ragcentre.audit import Action, Actor, Target, TargetType
from ragcentre.context import AppContext
from ragcentre.errors import ValidationFailed
from ragcentre.models import api
from ragcentre.providers.manager import ProviderRow
from ragcentre.providers.registry import get_type, provider_types
from ragcentre.providers.transport import team_config_limits, transport_of

router = APIRouter(tags=["providers"])


def _schema(spec: Any) -> dict[str, Any]:
    schema: dict[str, Any] = spec.config_model.model_json_schema()
    schema.pop("title", None)
    return schema


def _audit(ctx: AppContext, principal: Principal, action: Action, provider_id: str, team_id: str | None = None) -> None:
    team_id = team_id or authz.team_of_provider(ctx, provider_id)
    audit.record(ctx, Actor.of(principal), action, team_id=team_id, target=Target(TargetType.PROVIDER, provider_id))


def provider_out(ctx: AppContext, row: ProviderRow, usage: dict[str, int] | None = None) -> api.Provider:
    spec = get_type(row.kind, row.type)
    counts = usage if usage is not None else ctx.providers.usage_counts()
    return api.Provider(
        id=row.id,
        name=row.name,
        kind=row.kind,  # type: ignore[arg-type]
        type=row.type,
        config=row.config,
        fingerprint=row.fingerprint,
        secrets={k: api.SecretState(**v) for k, v in ctx.providers.secret_states(row.id, spec).items()},
        builtin=row.builtin,
        team_id=row.team_id,
        shared=row.shared,
        used_by_pipelines=counts.get(row.id, 0),
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


@router.get("/provider-types", response_model=api.Page[api.ProviderType])
def list_provider_types(params: PageParams = Depends(page_params)) -> api.Page[api.ProviderType]:
    items = []
    for spec in sorted(provider_types().values(), key=lambda s: (s.kind, s.type)):
        caps = None
        if spec.capabilities is not None:
            caps = api.StoreCapabilities(
                metrics=sorted(spec.capabilities.metrics),
                max_batch=spec.capabilities.max_batch,
                multi_vector=spec.capabilities.multi_vector,
                native_hybrid=spec.capabilities.native_hybrid,
                max_dim=spec.capabilities.max_dim,
                consistency=spec.capabilities.consistency,
                filter_exact=spec.capabilities.filter_exact,
                max_collections=spec.capabilities.max_collections,
            )
        items.append(
            api.ProviderType(
                kind=spec.kind,
                type=spec.type,
                label=spec.label,
                description=spec.description,
                config_schema=_schema(spec),
                fingerprint_fields=list(spec.fingerprint_fields),
                secret_keys=list(spec.secret_keys),
                capabilities=caps,
                transport=transport_of(spec.kind, spec.type).value,
                team_config_limits=team_config_limits(spec.kind, spec.type),
            )
        )
    part, nxt = params.page(items)
    return api.Page[api.ProviderType](items=part, next_cursor=nxt)


def visible_out(
    ctx: AppContext, principal: Principal, row: ProviderRow, usage: dict[str, int] | None = None
) -> api.Provider | api.SharedProvider:
    if row.shared and not (principal.platform_admin or principal.request_cache.get("open")):
        spec = ctx.providers.spec(row)
        capabilities = row.config.get("capabilities")
        if capabilities is None and spec.capabilities is not None:
            from dataclasses import asdict

            capabilities = asdict(spec.capabilities)
            capabilities["metrics"] = sorted(capabilities["metrics"])
        return api.SharedProvider(
            id=row.id,
            name=row.name,
            kind=row.kind,  # type: ignore[arg-type]
            type=row.type,
            model=row.config.get("model"),
            dimensions=row.config.get("dimensions"),
            capabilities=capabilities,
            options_schema=row.config.get("options_schema"),
        )
    if usage is None:
        team_id = row.team_id
        if team_id is None and not principal.platform_admin and not principal.request_cache.get("open"):
            usage = {}
            for own_team in authz.teams_with(ctx, principal, Capability.CORPUS_READ) or []:
                for provider_id, count in ctx.providers.usage_counts(own_team).items():
                    usage[provider_id] = usage.get(provider_id, 0) + count
        else:
            usage = ctx.providers.usage_counts(team_id)
    return provider_out(ctx, row, usage)


@router.get("/providers", response_model=api.Page[api.Provider | api.SharedProvider])
def list_providers(
    params: PageParams = Depends(page_params),
    ctx: AppContext = Depends(get_ctx),
    team: dict[str, Any] = Depends(get_team),
    principal: Principal = Depends(get_principal),
) -> api.Page[api.Provider | api.SharedProvider]:
    usage = ctx.providers.usage_counts(team["id"])
    part, nxt = params.page(ctx.providers.available(team["id"]))
    return api.Page[api.Provider | api.SharedProvider](
        items=[visible_out(ctx, principal, r, usage) for r in part], next_cursor=nxt
    )


def _published_out(ctx: AppContext, row: ProviderRow, usage: dict[str, int] | None = None) -> api.PublishedProvider:
    return api.PublishedProvider(
        **provider_out(ctx, row, usage).model_dump(), enabled_team_ids=ctx.providers.enabled_teams(row.id)
    )


@router.get("/shared-providers", response_model=api.Page[api.PublishedProvider])
def list_shared_providers(
    params: PageParams = Depends(page_params), ctx: AppContext = Depends(get_ctx)
) -> api.Page[api.PublishedProvider]:
    part, nxt = params.page([p for p in ctx.providers.list() if p.shared])
    usage = ctx.providers.usage_counts()
    return api.Page[api.PublishedProvider](items=[_published_out(ctx, p, usage) for p in part], next_cursor=nxt)


@router.post("/shared-providers", response_model=api.PublishedProvider, status_code=201)
def publish_provider(
    body: api.ProviderCreate, ctx: AppContext = Depends(get_ctx), principal: Principal = Depends(get_principal)
) -> api.PublishedProvider:
    row = ctx.providers.create(body.name, body.kind, body.type, body.config, shared=True)
    _audit(ctx, principal, Action.PROVIDER_PUBLISH, row.id)
    return _published_out(ctx, row)


@router.put("/providers/{provider_id}/teams/{team_id}", status_code=204)
def enable_provider(
    provider_id: str, team_id: str, ctx: AppContext = Depends(get_ctx), principal: Principal = Depends(get_principal)
) -> Response:
    authz.require_provider(ctx, principal, provider_id)
    authz.require_team(ctx, principal, team_id)
    ctx.providers.grant(provider_id, team_id)
    _audit(ctx, principal, Action.PROVIDER_ENABLE, provider_id, team_id)
    return Response(status_code=204)


@router.delete("/providers/{provider_id}/teams/{team_id}", status_code=204)
def disable_provider(
    provider_id: str, team_id: str, ctx: AppContext = Depends(get_ctx), principal: Principal = Depends(get_principal)
) -> Response:
    authz.require_provider(ctx, principal, provider_id)
    authz.require_team(ctx, principal, team_id)
    if not ctx.providers.get(provider_id).shared:
        raise ValidationFailed("Only shared providers can be enabled for a team.")
    ctx.providers.revoke(provider_id, team_id)
    _audit(ctx, principal, Action.PROVIDER_DISABLE, provider_id, team_id)
    return Response(status_code=204)


@router.post("/providers", response_model=api.Provider, status_code=201)
def create_provider(
    body: api.ProviderCreate,
    ctx: AppContext = Depends(get_ctx),
    team: dict[str, Any] = Depends(get_team),
    principal: Principal = Depends(get_principal),
) -> api.Provider:
    row = ctx.providers.create(body.name, body.kind, body.type, body.config, team_id=team["id"])
    _audit(ctx, principal, Action.PROVIDER_CREATE, row.id)
    return provider_out(ctx, row)


@router.get("/providers/{provider_id}", response_model=api.Provider | api.SharedProvider)
def get_provider(
    provider_id: str, ctx: AppContext = Depends(get_ctx), principal: Principal = Depends(get_principal)
) -> api.Provider | api.SharedProvider:
    authz.require_provider(ctx, principal, provider_id)
    return visible_out(ctx, principal, ctx.providers.get(provider_id))


@router.patch("/providers/{provider_id}", response_model=api.Provider)
def patch_provider(
    provider_id: str,
    body: api.ProviderPatch,
    response: Response,
    ctx: AppContext = Depends(get_ctx),
    principal: Principal = Depends(get_principal),
) -> api.Provider:
    authz.require_provider(ctx, principal, provider_id)
    row = ctx.providers.update(provider_id, body.config)
    _audit(ctx, principal, Action.PROVIDER_UPDATE, provider_id)
    if row.secrets_reset:
        response.headers["X-RAGCentre-Secrets-Reset"] = "true"
    return provider_out(ctx, row)


@router.delete("/providers/{provider_id}", status_code=204)
def delete_provider(
    provider_id: str, ctx: AppContext = Depends(get_ctx), principal: Principal = Depends(get_principal)
) -> Response:
    authz.require_provider(ctx, principal, provider_id)
    team_id = authz.team_of_provider(ctx, provider_id)
    ctx.providers.delete(provider_id)
    _audit(ctx, principal, Action.PROVIDER_DELETE, provider_id, team_id)
    return Response(status_code=204)


@router.post(
    "/providers/{provider_id}/test",
    response_model=api.ProviderTestResult | api.TeamProviderTestResult,
    response_model_exclude_unset=True,
)
def test_provider(
    provider_id: str,
    deep: bool = False,
    ctx: AppContext = Depends(get_ctx),
    principal: Principal = Depends(get_principal),
) -> api.ProviderTestResult | api.TeamProviderTestResult:
    """Check that a provider works. With ``deep=true`` a parser service also parses a sample
    document and reports which RAGCentre features its output feeds."""
    authz.require_provider(ctx, principal, provider_id)
    result = ctx.providers.test(provider_id, deep=deep)
    if not (principal.platform_admin or principal.request_cache.get("open")):
        return api.TeamProviderTestResult(
            ok=result["ok"],
            outcome=result.get("outcome", "other"),
            message="Provider check passed."
            if result["ok"]
            else "Provider check failed. Check the configuration or ask a platform administrator.",
        )
    return api.ProviderTestResult.model_validate(result)


@router.put("/providers/{provider_id}/secrets/{key}", response_model=api.Provider)
def set_secret(
    provider_id: str,
    key: str,
    body: api.SecretSet,
    ctx: AppContext = Depends(get_ctx),
    principal: Principal = Depends(get_principal),
) -> api.Provider:
    authz.require_provider(ctx, principal, provider_id)
    ctx.providers.set_secret(provider_id, key, env=body.env, value=body.value)
    _audit(ctx, principal, Action.PROVIDER_SECRET_SET, provider_id)
    return provider_out(ctx, ctx.providers.get(provider_id))


@router.delete("/providers/{provider_id}/secrets/{key}", response_model=api.Provider)
def delete_secret(
    provider_id: str, key: str, ctx: AppContext = Depends(get_ctx), principal: Principal = Depends(get_principal)
) -> api.Provider:
    authz.require_provider(ctx, principal, provider_id)
    ctx.providers.delete_secret(provider_id, key)
    _audit(ctx, principal, Action.PROVIDER_SECRET_DELETE, provider_id)
    return provider_out(ctx, ctx.providers.get(provider_id))
