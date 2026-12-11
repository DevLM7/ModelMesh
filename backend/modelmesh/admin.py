import asyncio
import csv
import io
import json
from collections import Counter, defaultdict
from decimal import Decimal
from typing import Annotated, Any
from uuid import uuid4

from argon2.exceptions import VerificationError
from cryptography.fernet import InvalidToken
from fastapi import APIRouter, Depends, Header, Query, Request, Response
from pydantic import Field, ValidationError
from sqlalchemy import delete, select, update

from .chat_content import DAY
from .database import AccessKey, Attempt, Audit, Record, RequestContent, RequestLog, Tenant, now
from .providers import ProviderError, endpoint
from .routing import PRESETS, provider_key
from .schema import (
    BudgetSpec,
    Chat,
    KeySpec,
    Login,
    MemberSpec,
    ModelSpec,
    Policy,
    ProjectSpec,
    ProviderSpec,
    Slug,
    Strict,
    TenantSpec,
)
from .security import (
    PASSWORDS,
    GatewayError,
    InferenceKey,
    Principal,
    audit,
    bearer,
    iso,
    session_principal,
    sign_in,
)

router = APIRouter(prefix="/admin")
COLLECTIONS: dict[str, tuple[str, type[Strict]]] = {
    "providers": ("provider", ProviderSpec),
    "models": ("model", ModelSpec),
    "policies": ("policy", Policy),
    "projects": ("project", ProjectSpec),
    "budgets": ("budget", BudgetSpec),
}


def gateway(request: Request):
    return request.app.state.gateway


async def principal(
    request: Request, authorization: Annotated[str | None, Header()] = None
) -> Principal:
    g = gateway(request)
    return await session_principal(g.db, g.state, g.config, bearer(authorization))


async def administrator(pr: Annotated[Principal, Depends(principal)]) -> Principal:
    if pr.role not in {"admin", "owner"}:
        raise GatewayError(403, "admin_required", "Workspace administrator permission is required")
    return pr


Reader = Annotated[Principal, Depends(principal)]
Admin = Annotated[Principal, Depends(administrator)]


@router.post("/session")
async def login(request: Request, body: Login, response: Response):
    g = gateway(request)
    response.headers["Cache-Control"] = "no-store"
    return await sign_in(
        g.db, g.state, g.config, body, request.client.host if request.client else "unknown"
    )


@router.delete("/session", status_code=204)
async def logout(request: Request, pr: Reader):
    g = gateway(request)
    await g.state.delete(
        "session:" + g.config.digest("session", bearer(request.headers.get("authorization")))
    )


@router.get("/session")
async def whoami(request: Request, pr: Reader):
    g = gateway(request)
    async with g.db.session() as db:
        tenant = await db.get(Tenant, pr.tenant)
    return {
        "tenant": pr.tenant,
        "username": pr.username,
        "role": pr.role,
        "workspace": tenant.data if tenant else {},
    }


class PasswordUpdate(Strict):
    current: str = Field(min_length=1, max_length=256, repr=False)
    password: str = Field(min_length=12, max_length=256, repr=False)


@router.post("/password")
async def change_password(request: Request, body: PasswordUpdate, pr: Reader):
    g = gateway(request)
    permit, _, retry = await g.state.admit(
        {f"password:{pr.tenant}:{pr.username}": (5, 0, 0)}, 0, 60
    )
    if not permit:
        raise GatewayError(
            429, "password_rate_limit", "Too many attempts to change the password", retry
        )
    member = await g.db.get(pr.tenant, "member", pr.username)
    if not member:
        raise GatewayError(401, "invalid_session", "Session expired")
    try:
        await asyncio.to_thread(PASSWORDS.verify, member["password"], body.current)
    except VerificationError as exc:
        raise GatewayError(401, "invalid_password", "Current password is incorrect") from exc
    password = await asyncio.to_thread(PASSWORDS.hash, body.password)
    async with g.db.write(pr.tenant) as db:
        row = await db.get(Record, (pr.tenant, "member", pr.username))
        if not row or row.data["password"] != member["password"]:
            raise GatewayError(409, "password_changed", "Account password has changed")
        row.data = {**row.data, "password": password}
        audit(db, pr.tenant, pr.username, "account.password.update")
    return {"updated": True}


@router.get("/tenants")
async def tenants(request: Request, pr: Reader):
    g = gateway(request)
    async with g.db.session() as db:
        query = select(Tenant).order_by(Tenant.id)
        if pr.role != "owner":
            query = query.where(Tenant.id == pr.tenant)
        rows = await db.scalars(query)
        return [{"id": row.id, **row.data} for row in rows]


class NewTenant(Strict):
    settings: TenantSpec
    username: Slug
    password: str = Field(min_length=12, max_length=256, repr=False)


@router.post("/tenants/{id}", status_code=201)
async def create_tenant(request: Request, id: Slug, body: NewTenant, pr: Admin):
    if pr.role != "owner":
        raise GatewayError(403, "owner_required", "Deployment owner permission is required")
    g = gateway(request)
    digest = await asyncio.to_thread(PASSWORDS.hash, body.password)
    async with g.db.write() as db:
        if await db.get(Tenant, id):
            raise GatewayError(409, "tenant_exists", "Workspace already exists")
        db.add(Tenant(id=id, data=body.settings.model_dump(mode="json")))
        await db.flush()
        db.add_all(
            [
                Record(
                    tenant=id,
                    kind="project",
                    id="default",
                    data=ProjectSpec(label="Default project").model_dump(),
                ),
                Record(
                    tenant=id,
                    kind="member",
                    id=body.username,
                    data={"role": "admin", "password": digest},
                ),
            ]
        )
        audit(db, pr.tenant, pr.username, "tenant.create " + id)
    return {"id": id, **body.settings.model_dump()}


@router.put("/settings")
async def update_settings(request: Request, body: TenantSpec, pr: Admin):
    g = gateway(request)
    async with g.db.write(pr.tenant) as db:
        tenant = await db.get(Tenant, pr.tenant)
        if not tenant:
            raise GatewayError(404, "not_found", "Workspace is unavailable")
        body = body.model_copy(
            update={
                field: tenant.data[field]
                for field in ("log_chat_content", "content_retention_days")
                if field in tenant.data and field not in body.model_fields_set
            }
        )
        content = RequestContent.tenant == pr.tenant
        if tenant.data.get("log_chat_content") and not body.log_chat_content:
            await db.execute(delete(RequestContent).where(content))
        elif body.content_retention_days < tenant.data.get("content_retention_days", 7):
            deadline = RequestContent.created + body.content_retention_days * DAY
            await db.execute(
                update(RequestContent)
                .where(content, RequestContent.expires > deadline)
                .values(expires=deadline)
            )
            await db.execute(delete(RequestContent).where(content, RequestContent.expires <= now()))
        tenant.data = body.model_dump(mode="json")
        audit(db, pr.tenant, pr.username, "settings.update")
    return body


@router.get("/members")
async def members(request: Request, pr: Admin):
    rows = await gateway(request).db.catalog(pr.tenant, "member")
    return [{"id": id, "role": item["role"]} for id, item in rows["member"].items()]


@router.put("/members/{id}")
async def member(request: Request, id: Slug, body: MemberSpec, pr: Admin):
    g = gateway(request)
    digest = await asyncio.to_thread(PASSWORDS.hash, body.password)
    async with g.db.write(pr.tenant) as db:
        old = await db.get(Record, (pr.tenant, "member", id))
        if old and (old.data["role"] == "owner" or id == pr.username):
            raise GatewayError(403, "protected_member", "This account is protected")
        await db.merge(
            Record(
                tenant=pr.tenant, kind="member", id=id, data={"role": body.role, "password": digest}
            )
        )
        audit(db, pr.tenant, pr.username, "member.update " + id)
    return {"id": id, "role": body.role}


@router.get("/keys")
async def keys(request: Request, pr: Admin):
    g = gateway(request)
    async with g.db.session() as db:
        rows = await db.scalars(
            select(AccessKey).where(AccessKey.tenant == pr.tenant).order_by(AccessKey.id)
        )
        return [
            {"id": row.id, "revoked": row.revoked, "last_used": iso(row.last_used), **row.data}
            for row in rows
        ]


@router.post("/keys", status_code=201)
async def create_key(request: Request, body: KeySpec, pr: Admin, response: Response):
    import secrets

    g = gateway(request)
    if body.expires_at and (body.expires_at.tzinfo is None or body.expires_at.timestamp() <= now()):
        raise GatewayError(
            400, "invalid_expiry", "Expiration must be a future timestamp with a timezone"
        )
    id = uuid4().hex
    token = "mmk_" + secrets.token_urlsafe(32)
    async with g.db.write(pr.tenant) as db:
        if not await db.get(Record, (pr.tenant, "project", body.project)):
            raise GatewayError(404, "not_found", "Project was not found")
        for kind, names in (("model", body.models), ("provider", body.providers)):
            for name in names:
                if not await db.get(Record, (pr.tenant, kind, name)):
                    raise GatewayError(404, "not_found", f"Referenced {kind} was not found")
        db.add(
            AccessKey(
                id=id,
                tenant=pr.tenant,
                digest=g.config.digest("api", token),
                data=body.model_dump(mode="json"),
            )
        )
        audit(db, pr.tenant, pr.username, "key.create " + id)
    response.headers["Cache-Control"] = "no-store"
    return {"id": id, "key": token, **body.model_dump(mode="json")}


@router.delete("/keys/{id}", status_code=204)
async def revoke_key(request: Request, id: Slug, pr: Admin):
    g = gateway(request)
    async with g.db.write(pr.tenant) as db:
        row = await db.get(AccessKey, id)
        if not row or row.tenant != pr.tenant:
            raise GatewayError(404, "not_found", "Key was not found")
        row.revoked = True
        audit(db, pr.tenant, pr.username, "key.revoke " + id)


@router.post("/providers/{id}/check")
async def check_provider(request: Request, id: Slug, pr: Admin):
    import httpx

    g = gateway(request)
    data = await g.db.get(pr.tenant, "provider", id)
    if not data:
        raise GatewayError(404, "not_found", "Provider was not found")
    spec = ProviderSpec.model_validate(data)
    result = {"status": "reachable", "checked_at": iso(now()), "kind": spec.kind}
    try:
        await g.adapters.check(spec)
    except (httpx.HTTPError, ProviderError, ValueError) as exc:
        result["status"] = exc.code if isinstance(exc, ProviderError) else "unreachable"
    await g.state.put(f"health:{pr.tenant}:{id}", result, 3600)
    return result


def public_provider(id: str, data: dict) -> dict:
    return {
        "id": id,
        **{k: v for k, v in data.items() if k != "credential"},
        "credential_set": bool(data.get("credential")),
    }


@router.post("/cache/{project}/invalidate")
async def invalidate(request: Request, project: Slug, pr: Admin):
    g = gateway(request)
    async with g.db.write(pr.tenant) as db:
        if not await db.get(Record, (pr.tenant, "project", project)):
            raise GatewayError(404, "not_found", "Project was not found")
        audit(db, pr.tenant, pr.username, "cache.invalidate " + project)
    await g.state.put(f"cache-version:{pr.tenant}:{project}", uuid4().hex, 172_800)
    return {"invalidated": True}


class Simulation(Strict):
    request: Chat
    project: Slug = "default"
    key_id: Slug | None = None
    policy: Policy | None = None


@router.post("/routing/simulate")
async def simulate(request: Request, body: Simulation, pr: Admin):
    g = gateway(request)
    async with g.db.session() as db:
        tenant = await db.get(Tenant, pr.tenant)
        access = await db.get(AccessKey, body.key_id) if body.key_id else None
        if body.key_id and (
            not access
            or access.revoked
            or access.tenant != pr.tenant
            or access.data["project"] != body.project
        ):
            raise GatewayError(404, "not_found", "Key was not found")
    if not tenant:
        raise GatewayError(404, "not_found", "Workspace was not found")
    spec = (
        KeySpec.model_validate(access.data)
        if access
        else KeySpec(label="simulation", project=body.project, allow_mock=True)
    )
    key = InferenceKey(
        pr.tenant,
        access.id if access else "simulation",
        spec,
        TenantSpec.model_validate(tenant.data),
    )
    decision, _, _ = await g.route(key, body.request, simulate=True, override=body.policy)
    return decision.explanation


def request_item(row: RequestLog) -> dict:
    return {
        "id": row.id,
        "project": row.project,
        "key_id": row.key,
        "created_at": iso(row.created),
        "status": row.status,
        "model": row.model,
        "provider": row.provider,
        "latency_ms": row.latency_ms,
        "cost": row.data.get("total_cost", "0"),
        "cache": row.data.get("cache"),
        "kind": row.data.get("selected_kind"),
        "strategy": row.data.get("strategy"),
    }


@router.get("/requests")
async def requests(
    request: Request,
    pr: Reader,
    limit: int = Query(25, ge=1, le=200),
    offset: int = Query(0, ge=0),
    id: str | None = Query(None, max_length=63),
    project: Slug | None = None,
    provider: Slug | None = None,
    model: Slug | None = None,
    status: Slug | None = None,
    after: float | None = None,
    before: float | None = None,
    min_latency: float | None = Query(None, ge=0),
    key_id: Slug | None = None,
    export: bool = False,
):
    query = select(RequestLog).where(RequestLog.tenant == pr.tenant)
    for column, value in (
        (RequestLog.project, project),
        (RequestLog.provider, provider),
        (RequestLog.model, model),
        (RequestLog.status, status),
        (RequestLog.key, key_id),
    ):
        if value is not None:
            query = query.where(column == value)
    if id:
        query = query.where(RequestLog.id.startswith(id, autoescape=True))
    if after is not None:
        query = query.where(RequestLog.created >= after)
    if before is not None:
        query = query.where(RequestLog.created <= before)
    if min_latency is not None:
        query = query.where(RequestLog.latency_ms >= min_latency)
    async with gateway(request).db.session() as db:
        rows = await db.scalars(
            query.order_by(RequestLog.created.desc(), RequestLog.id).offset(offset).limit(limit + 1)
        )
        items = [request_item(row) for row in rows]
    if export:
        return csv_response(items[:limit], "modelmesh-requests.csv")
    return {"data": items[:limit], "has_more": len(items) > limit}


def csv_response(items: list[dict], filename: str):
    output = io.StringIO()
    if items:
        writer = csv.DictWriter(output, list(items[0]))
        writer.writeheader()
        writer.writerows(
            {
                key: "'" + value
                if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r"))
                else value
                for key, value in item.items()
            }
            for item in items
        )
    return Response(
        output.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/requests/{id}")
async def inspect(request: Request, id: Slug, pr: Reader):
    async with gateway(request).db.session() as db:
        row = await db.get(RequestLog, id)
        if not row or row.tenant != pr.tenant:
            raise GatewayError(404, "not_found", "Request was not found")
        result = {**request_item(row), "explanation": row.data}
        if pr.role in {"admin", "owner"}:
            result["content_available"] = bool(
                await db.scalar(
                    select(RequestContent.request).where(
                        RequestContent.request == id,
                        RequestContent.tenant == pr.tenant,
                        RequestContent.expires > now(),
                    )
                )
            )
        return result


@router.get("/requests/{id}/content")
async def inspect_content(request: Request, id: Slug, pr: Admin):
    g = gateway(request)
    async with g.db.write(pr.tenant) as db:
        row = await db.scalar(
            select(RequestContent).where(
                RequestContent.request == id,
                RequestContent.tenant == pr.tenant,
                RequestContent.expires > now(),
            )
        )
        if not row:
            raise GatewayError(404, "not_found", "No captured chat content is available")
        try:
            content = json.loads(g.config.cipher("request-content").decrypt(row.payload.encode()))
        except InvalidToken as exc:
            raise GatewayError(
                503, "content_unavailable", "Captured content is unavailable"
            ) from exc
        audit(db, pr.tenant, pr.username, "request.content.inspect " + id)
        return {**content, "expires_at": iso(row.expires)}


@router.get("/budget-events")
async def budget_events(request: Request, pr: Admin):
    async with gateway(request).db.session() as db:
        rows = await db.scalars(
            select(Audit)
            .where(Audit.tenant == pr.tenant, Audit.action.startswith("budget.warning "))
            .order_by(Audit.created.desc())
            .limit(100)
        )
        return [
            {
                "id": row.id,
                "budget": row.action.removeprefix("budget.warning "),
                "created_at": iso(row.created),
            }
            for row in rows
        ]


class Feedback(Strict):
    score: float = Field(ge=0, le=1)


@router.post("/requests/{id}/feedback")
async def feedback(request: Request, id: Slug, body: Feedback, pr: Admin):
    g = gateway(request)
    async with g.db.write(pr.tenant) as db:
        row = await db.get(RequestLog, id)
        if not row or row.tenant != pr.tenant:
            raise GatewayError(404, "not_found", "Request was not found")
        if (
            row.status != "success"
            or not row.model
            or not row.data.get("task")
            or row.created < now() - 30 * 86400
            or row.data.get("cache") in {"hit", "semantic_hit"}
        ):
            raise GatewayError(
                409, "not_evaluable", "Feedback requires a recent completed provider request"
            )
        existing = row.data.get("feedback")
        if existing is not None and existing != body.score:
            raise GatewayError(409, "feedback_exists", "A quality score already exists")
        if existing is None:
            row.data = {**row.data, "feedback": body.score}
            audit(db, pr.tenant, pr.username, "request.feedback " + id)
        history = f"history:{pr.tenant}:{row.model}:{row.data['task']}"
    await g.state.feedback(history, f"feedback:{pr.tenant}:{id}", body.score)
    return body


def percentile(values: list[float], p: float) -> float | None:
    from math import ceil

    return round(sorted(values)[max(0, ceil(p * len(values)) - 1)], 3) if values else None


@router.get("/analytics")
async def analytics(
    request: Request,
    pr: Reader,
    days: int = Query(7, ge=1, le=90),
    project: Slug | None = None,
):
    since = now() - days * 86400
    query = select(RequestLog).where(RequestLog.tenant == pr.tenant, RequestLog.created >= since)
    aq = select(Attempt).where(Attempt.tenant == pr.tenant, Attempt.created >= since)
    if project:
        query = query.where(RequestLog.project == project)
        aq = aq.where(Attempt.project == project)
    async with gateway(request).db.session() as db:
        requests = list(await db.scalars(query.order_by(RequestLog.created.desc()).limit(10_001)))
        attempts = list(await db.scalars(aq.order_by(Attempt.created.desc()).limit(30_001)))
    latency = [row.latency_ms for row in requests[:10_000] if row.latency_ms is not None]
    ttft = [row.data["ttft_ms"] for row in requests[:10_000] if "ttft_ms" in row.data]
    series: dict[str, dict] = defaultdict(
        lambda: {"requests": 0, "successes": 0, "cost": Decimal(0), "tokens": 0}
    )
    groups: dict[str, Counter] = {"provider": Counter(), "model": Counter(), "strategy": Counter()}
    statuses: Counter = Counter()
    cache: Counter = Counter()
    fallback = 0
    for row in requests[:10_000]:
        day = (iso(row.created) or "")[:10]
        series[day]["requests"] += 1
        series[day]["successes"] += row.status == "success"
        statuses[row.status] += 1
        cache[row.data.get("cache", "bypass")] += 1
        for dimension, name in (
            ("provider", row.provider),
            ("model", row.model),
            ("strategy", row.data.get("strategy")),
        ):
            if name:
                groups[dimension][name] += 1
        fallback += len({a["model"] for a in row.data.get("attempts", []) if "id" in a}) > 1
    spend: dict[str, Decimal] = defaultdict(Decimal)
    provider_cost: dict[str, Decimal] = defaultdict(Decimal)
    tokens: Counter = Counter()
    for row in attempts[:30_000]:
        day = (iso(row.created) or "")[:10]
        spend[row.status] += row.amount
        provider_cost[row.provider] += row.amount
        series[day]["cost"] += row.amount
        for direction in ("prompt_tokens", "completion_tokens"):
            amount = (row.data.get("usage") or {}).get(direction, 0)
            tokens[direction] += amount
            series[day]["tokens"] += amount
    return {
        "total": sum(statuses.values()),
        "success": statuses["success"],
        "statuses": statuses,
        "cache": cache,
        "avg_ms": round(sum(latency) / len(latency), 3) if latency else None,
        "p50_ms": percentile(latency, 0.5),
        "p95_ms": percentile(latency, 0.95),
        "p99_ms": percentile(latency, 0.99),
        "ttft_p95_ms": percentile(ttft, 0.95),
        "tokens": tokens,
        "spend": {k: str(v) for k, v in spend.items()},
        "groups": groups,
        "provider_cost": {k: str(v) for k, v in provider_cost.items()},
        "fallbacks": fallback,
        "series": [
            {"day": day, **values, "cost": str(values["cost"])}
            for day, values in sorted(series.items())
        ],
        "truncated": len(requests) > 10_000 or len(attempts) > 30_000,
    }


@router.get("/audit")
async def audits(request: Request, pr: Admin):
    async with gateway(request).db.session() as db:
        rows = await db.scalars(
            select(Audit).where(Audit.tenant == pr.tenant).order_by(Audit.created.desc()).limit(100)
        )
        return [
            {"actor": row.actor, "action": row.action, "created_at": iso(row.created)}
            for row in rows
        ]


@router.get("/{collection}")
async def list_collection(request: Request, collection: str, pr: Reader):
    if collection not in COLLECTIONS:
        raise GatewayError(404, "not_found", "Resource was not found")
    kind = COLLECTIONS[collection][0]
    g = gateway(request)
    if kind == "budget":
        async with g.db.session() as db:
            rows = await g.db.balances(db, pr.tenant)
        return [
            {key: str(value) if isinstance(value, Decimal) else value for key, value in row.items()}
            for row in rows
        ]
    rows = (await g.db.catalog(pr.tenant, kind))[kind]
    result = []
    for id, data in rows.items():
        row = {"id": id, **data}
        if kind == "provider":
            row = public_provider(id, data)
            live = await g.state.get(provider_key(pr.tenant, id)) or {}
            until = live.get("open_until", 0)
            row.update(
                circuit="open" if until > now() else ("half_open" if until else "closed"),
                active=sum(expires > now() for expires in live.get("leases", {}).values()),
                health=await g.state.get(f"health:{pr.tenant}:{id}"),
                history=await g.state.get(f"provider-history:{pr.tenant}:{id}"),
            )
        elif kind == "model":
            row["history"] = {
                task: observed
                for task in (
                    "general",
                    "coding",
                    "math",
                    "summarization",
                    "translation",
                    "extraction",
                    "structured",
                    "classification",
                    "rag",
                    "creative",
                    "multimodal",
                    "embedding",
                )
                if (observed := await g.state.get(f"history:{pr.tenant}:{id}:{task}"))
            }
        result.append(row)
    return result


@router.put("/{collection}/{id}")
async def put_collection(
    request: Request, collection: str, id: Slug, body: dict[str, Any], pr: Admin
):
    if collection not in COLLECTIONS:
        raise GatewayError(404, "not_found", "Resource was not found")
    kind, schema = COLLECTIONS[collection]
    g = gateway(request)
    try:
        spec = schema.model_validate(body)
    except ValidationError as exc:
        raise GatewayError(
            400,
            "validation_error",
            "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()),
        ) from exc
    async with g.db.write(pr.tenant) as db:
        old = await db.get(Record, (pr.tenant, kind, id))
        if not old:
            current = list(
                await db.scalars(
                    select(Record.id).where(Record.tenant == pr.tenant, Record.kind == kind)
                )
            )
            if len(current) >= g.config.registry_limit:
                raise GatewayError(409, "registry_full", "Workspace registry limit reached")
        data = spec.model_dump(mode="json")
        if isinstance(spec, ProviderSpec):
            try:
                endpoint(spec, g.config)
            except ValueError as exc:
                raise GatewayError(400, "invalid_endpoint", str(exc)) from exc
            credential = spec.credential
            if (
                credential is None
                and old
                and old.data["kind"] == spec.kind
                and old.data.get("base_url") == spec.base_url
            ):
                data["credential"] = old.data.get("credential")
            elif credential:
                data["credential"] = g.config.cipher().encrypt(credential.encode()).decode()
            if spec.kind not in {"mock", "ollama", "custom"} and not data["credential"]:
                raise GatewayError(400, "missing_credential", "Provider requires a credential")
        if isinstance(spec, ModelSpec):
            if not await db.get(Record, (pr.tenant, "provider", spec.provider)):
                raise GatewayError(404, "not_found", "Provider was not found")
            if spec.effective_at.tzinfo is None:
                raise GatewayError(
                    400, "invalid_pricing", "Pricing effective timestamp requires a timezone"
                )
        if isinstance(spec, ProjectSpec) and spec.default_policy not in PRESETS:
            if not await db.get(Record, (pr.tenant, "policy", spec.default_policy)):
                raise GatewayError(404, "not_found", "Routing policy was not found")
        if isinstance(spec, BudgetSpec) and spec.subject:
            subject = (
                await db.get(AccessKey, spec.subject)
                if spec.scope == "key"
                else await db.get(Record, (pr.tenant, "project", spec.subject))
            )
            if not subject or subject.tenant != pr.tenant:
                raise GatewayError(404, "not_found", "Budget subject was not found")
        await db.merge(Record(tenant=pr.tenant, kind=kind, id=id, data=data))
        audit(db, pr.tenant, pr.username, f"{kind}.update {id}")
    return public_provider(id, data) if kind == "provider" else {"id": id, **data}
