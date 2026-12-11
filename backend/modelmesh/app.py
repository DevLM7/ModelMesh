import asyncio
import hmac
import json
from contextlib import asynccontextmanager, suppress
from typing import Annotated
from uuid import uuid4

import httpx
from fastapi import Depends, FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response, StreamingResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from redis.exceptions import RedisError
from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import SQLAlchemyError
from starlette.middleware.cors import CORSMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send

from .admin import router as admin_router
from .chat_content import ChatCapture
from .config import Settings
from .database import (
    Attempt,
    Audit,
    BenchmarkJob,
    Database,
    RequestContent,
    RequestLog,
    Tenant,
    now,
)
from .gateway import Gateway
from .providers import Adapters
from .schema import Chat, Embedding
from .security import GatewayError, InferenceKey, authenticate_key, bearer, bootstrap
from .semantic import SemanticCache
from .state import Contention, State
from .telemetry import Telemetry


class Boundary:
    def __init__(self, app: ASGIApp, maximum: int):
        self.app = app
        self.maximum = maximum

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        scope.setdefault("state", {})["id"] = uuid4().hex
        id = scope["state"]["id"]

        async def headers(message):
            if message["type"] == "http.response.start":
                message["headers"] = [
                    *message.get("headers", []),
                    (b"x-request-id", id.encode()),
                    (b"x-content-type-options", b"nosniff"),
                    (b"x-frame-options", b"DENY"),
                    (b"referrer-policy", b"no-referrer"),
                    (b"cache-control", b"no-store"),
                ]
            await send(message)

        async def dispatch(incoming: Receive):
            metrics = scope["app"].state.gateway.metrics
            with metrics.span("gateway_request") as span:
                if span is not None:
                    span.set_attribute("modelmesh.request_id", id)
                await self.app(scope, incoming, headers)

        if scope["method"] not in {"POST", "PUT", "PATCH"}:
            await dispatch(receive)
            return
        content = bytearray()
        try:
            async with asyncio.timeout(15):
                while True:
                    event = await receive()
                    if event["type"] == "http.disconnect":
                        return
                    content.extend(event.get("body", b""))
                    if len(content) > self.maximum:
                        await JSONResponse(
                            GatewayError(
                                413, "body_too_large", "Request body exceeds configured limit"
                            ).payload(),
                            413,
                        )(scope, receive, headers)
                        return
                    if not event.get("more_body"):
                        break
        except TimeoutError:
            await JSONResponse(
                GatewayError(408, "body_timeout", "Request body deadline exceeded").payload(), 408
            )(scope, receive, headers)
            return
        delivered = False

        async def replay():
            nonlocal delivered
            if delivered:
                return await receive()
            delivered = True
            return {"type": "http.request", "body": bytes(content), "more_body": False}

        await dispatch(replay)


async def retention(database: Database, settings: Settings, semantic: SemanticCache | None) -> None:
    while True:
        try:
            async with database.session.begin() as db:
                await db.execute(delete(RequestContent).where(RequestContent.expires <= now()))
                tenants = list(await db.scalars(select(Tenant)))
            for tenant in tenants:
                cutoff = now() - tenant.data.get("retention_days", 30) * 86400
                billing_cutoff = min(cutoff, now() - 32 * 86400)
                async with database.session.begin() as db:
                    cutoff_active = now() - max(120, 2 * settings.deadline_seconds)
                    await db.execute(
                        update(Attempt)
                        .where(
                            Attempt.tenant == tenant.id,
                            Attempt.status == "reserved",
                            Attempt.created < cutoff_active,
                        )
                        .values(status="estimated")
                    )
                    await db.execute(
                        update(RequestLog)
                        .where(
                            RequestLog.tenant == tenant.id,
                            RequestLog.status == "active",
                            RequestLog.created < cutoff_active,
                        )
                        .values(status="interrupted")
                    )
                    await db.execute(
                        delete(Attempt).where(
                            Attempt.tenant == tenant.id, Attempt.created < billing_cutoff
                        )
                    )
                    await db.execute(
                        delete(RequestLog).where(
                            RequestLog.tenant == tenant.id, RequestLog.created < billing_cutoff
                        )
                    )
                    await db.execute(
                        delete(Audit).where(Audit.tenant == tenant.id, Audit.created < cutoff)
                    )
            if semantic:
                await semantic.cleanup()
        except SQLAlchemyError:
            import logging

            logging.getLogger("modelmesh").error("Retention cleanup failed")
        await asyncio.sleep(3600)


def create_app(settings: Settings | None = None, *, benchmark_worker: bool = True) -> FastAPI:
    from .experiment_jobs import router as benchmark_router
    from .experiment_jobs import worker

    cfg = settings or Settings()  # type: ignore[call-arg]

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        db = Database(cfg.database_url)
        state = State(cfg.redis_url)
        telemetry = Telemetry(cfg.trace_endpoint)
        async with httpx.AsyncClient(
            follow_redirects=False,
            trust_env=False,
            limits=httpx.Limits(max_connections=512, max_keepalive_connections=128),
        ) as client:
            tasks = []
            try:
                await bootstrap(db, cfg)
                if state.redis:
                    await state.redis.execute_command("PING")
                semantic = SemanticCache(db) if cfg.semantic_cache else None
                if semantic:
                    await semantic.initialize()
                app.state.gateway = Gateway(
                    db, state, Adapters(client, cfg), cfg, telemetry, semantic
                )
                tasks.append(asyncio.create_task(retention(db, cfg, semantic)))
                if benchmark_worker:
                    tasks.append(asyncio.create_task(worker(app.state.gateway)))
                yield
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                if state.redis:
                    await state.redis.aclose()
                await db.engine.dispose()
                if telemetry.provider:
                    await asyncio.to_thread(telemetry.provider.shutdown)

    app = FastAPI(title="ModelMesh", version="0.1.0", lifespan=lifespan)
    app.add_middleware(Boundary, maximum=cfg.max_body_bytes)
    if cfg.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=[x.strip() for x in cfg.cors_origins.split(",") if x.strip()],
            allow_methods=["GET", "POST", "PUT", "DELETE"],
            allow_headers=["Authorization", "Content-Type"],
            expose_headers=["X-Request-ID", "Retry-After"],
        )

    @app.exception_handler(GatewayError)
    async def gateway_error(request: Request, exc: GatewayError):
        headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
        return JSONResponse(exc.payload(), exc.status, headers=headers)

    @app.exception_handler(RequestValidationError)
    async def validation(request: Request, exc: RequestValidationError):
        message = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()[:8])
        return await gateway_error(request, GatewayError(400, "validation_error", message))

    async def unavailable(request: Request, exc: Exception):
        return await gateway_error(
            request, GatewayError(503, "service_unavailable", "Gateway state is unavailable", 1)
        )

    for error in (RedisError, Contention, SQLAlchemyError):
        app.add_exception_handler(error, unavailable)

    async def key(request: Request, authorization: Annotated[str | None, Header()] = None):
        g = request.app.state.gateway
        with g.metrics.span("authentication"):
            return await authenticate_key(g.db, cfg, bearer(authorization))

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.get("/ready")
    async def ready(request: Request):
        g = request.app.state.gateway
        async with g.db.session() as db:
            await db.execute(text("SELECT 1 FROM tenants LIMIT 1"))
            await db.execute(select(RequestContent.request).limit(1))
            if benchmark_worker:
                await db.execute(select(BenchmarkJob.id).limit(1))
        if g.state.redis:
            await g.state.redis.execute_command("PING")
        return {"status": "ready", "coordination": "redis" if g.state.redis else "local"}

    @app.get("/metrics")
    async def metrics(request: Request):
        auth = request.headers.get("authorization", "")
        if cfg.metrics_token and not hmac.compare_digest(
            auth.encode(), ("Bearer " + cfg.metrics_token).encode()
        ):
            raise GatewayError(401, "invalid_key", "Metrics credential required")
        return Response(
            generate_latest(request.app.state.gateway.metrics.registry),
            media_type=CONTENT_TYPE_LATEST,
        )

    @app.get("/v1/models")
    async def models(request: Request, access: Annotated[InferenceKey, Depends(key)]):
        data = await request.app.state.gateway.db.catalog(access.tenant, "model", "provider")
        result = [{"id": "auto", "object": "model", "created": 0, "owned_by": "modelmesh"}]
        for id, model in data["model"].items():
            provider = data["provider"].get(model["provider"], {})
            if (
                not model["enabled"]
                or not provider.get("enabled")
                or (provider["kind"] == "mock" and not access.spec.allow_mock)
                or (access.spec.private and not provider["private"])
                or (access.spec.models and id not in access.spec.models)
                or (access.spec.providers and model["provider"] not in access.spec.providers)
            ):
                continue
            result.append({"id": id, "object": "model", "created": 0, "owned_by": provider["kind"]})
        return {"object": "list", "data": result}

    async def invoke(request: Request, body: Chat | Embedding, access: InferenceKey):
        g = request.app.state.gateway
        generator = g.run(access, body, request.state.id)
        streaming = isinstance(body, Chat) and body.stream
        capture = ChatCapture.start(body, access) if isinstance(body, Chat) else None

        # Monitor socket disconnect while waiting for the first upstream event.
        async def full_response():
            first = await anext(generator)
            await anext(generator, None)
            return first

        task = asyncio.create_task(generator.__anext__() if streaming else full_response())

        async def disconnected():
            while (await request.receive())["type"] != "http.disconnect":
                pass

        connection = asyncio.create_task(disconnected())
        try:
            done, _ = await asyncio.wait((task, connection), return_when=asyncio.FIRST_COMPLETED)
            if task not in done:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
                raise GatewayError(499, "cancelled", "Client disconnected")
            first = task.result()
        finally:
            connection.cancel()
            with suppress(asyncio.CancelledError):
                await connection
            if not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            if not streaming or task.cancelled():
                await generator.aclose()
        if not streaming:
            if capture:
                capture.append(first, "message")
                await capture.save(g.db, g.config, access.tenant, request.state.id)
            return first

        async def events():
            try:
                if capture:
                    capture.append(first, "delta")
                yield "data: " + json.dumps(first, ensure_ascii=False) + "\n\n"
                async for event in generator:
                    if capture:
                        capture.append(event, "delta")
                    yield "data: " + json.dumps(event, ensure_ascii=False) + "\n\n"
                if capture:
                    await capture.save(g.db, g.config, access.tenant, request.state.id)
                yield "data: [DONE]\n\n"
            except GatewayError as exc:
                yield "data: " + json.dumps(exc.payload()) + "\n\n"
            except (SQLAlchemyError, RedisError, Contention):
                yield (
                    "data: "
                    + json.dumps(
                        GatewayError(
                            503, "service_unavailable", "Gateway state is unavailable"
                        ).payload()
                    )
                    + "\n\n"
                )
            finally:
                # Starlette cancels its task group on disconnect; shield persistent accounting.
                from anyio import CancelScope

                with CancelScope(shield=True):
                    await generator.aclose()

        return StreamingResponse(
            events(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"}
        )

    @app.post("/v1/chat/completions")
    async def chat(request: Request, body: Chat, access: Annotated[InferenceKey, Depends(key)]):
        return await invoke(request, body, access)

    @app.post("/v1/embeddings")
    async def embeddings(
        request: Request, body: Embedding, access: Annotated[InferenceKey, Depends(key)]
    ):
        return await invoke(request, body, access)

    app.include_router(benchmark_router)
    app.include_router(admin_router)
    return app
