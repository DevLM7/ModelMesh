import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import aclosing, asynccontextmanager
from decimal import Decimal
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Request
from redis.exceptions import RedisError
from sqlalchemy import delete, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from .admin import Admin, Reader, csv_response, gateway
from .benchmarks import (
    Experiment,
    benchmark_report,
    experiment_cases,
    measurement_row,
    measurements,
    summarize,
)
from .database import (
    AccessKey,
    Attempt,
    BenchmarkCheckpoint,
    BenchmarkJob,
    Database,
    RequestLog,
    Tenant,
    now,
)
from .gateway import Gateway, benchmark_catalog_revision
from .schema import Chat, KeySpec, MeshOptions, Message, ModelSpec, ProviderSpec, TenantSpec
from .security import GatewayError, InferenceKey, audit, iso

router = APIRouter(prefix="/admin/benchmarks")
logger = logging.getLogger("modelmesh")
POLL_SECONDS = 0.5
LEASE_SECONDS = 30
JOB_TTL = 24 * 3600
ACTIVE = ("queued", "running")


class LeaseLost(Exception):
    pass


@asynccontextmanager
async def job_transaction(database: Database) -> AsyncIterator[AsyncSession]:
    # SQLite lacks row locks. Its existing write transaction serializes local workers.
    async with database.write() if database.sqlite else database.session.begin() as session:
        yield session


@asynccontextmanager
async def owned_job(
    database: Database,
    claim: BenchmarkJob,
) -> AsyncIterator[tuple[AsyncSession, BenchmarkJob]]:
    async with job_transaction(database) as session:
        job = await session.get(BenchmarkJob, claim.id, with_for_update=not database.sqlite)
        if not job or not job.owned_by(claim.lease_owner):
            raise LeaseLost
        yield session, job


async def finish(
    session: AsyncSession,
    job: BenchmarkJob,
    report: dict | None = None,
    *,
    error: str | None = None,
) -> None:
    job.status = "failed" if error else "complete"
    job.completed = now()
    job.error = error
    job.payload = None
    job.report = report
    job.lease_owner = None
    job.lease_until = 0
    if job.mode == "live":
        key = await session.get(AccessKey, job.id)
        if key:
            key.revoked = True


async def claim_next(database: Database) -> BenchmarkJob | None:
    async with job_transaction(database) as session:
        instant = now()
        query = (
            select(BenchmarkJob)
            .where(
                BenchmarkJob.status.in_(ACTIVE),
                (BenchmarkJob.lease_until <= instant) | (BenchmarkJob.expires <= instant),
            )
            .order_by(BenchmarkJob.created, BenchmarkJob.id)
            .limit(1)
        )
        if not database.sqlite:
            query = query.with_for_update(skip_locked=True)
        job = await session.scalar(query)
        if not job:
            return None
        if job.expires <= instant:
            await finish(session, job, error="Experiment expired before completion")
            return None
        job.status = "running"
        job.started = job.started or instant
        job.lease_owner = uuid4().hex
        job.lease_until = instant + LEASE_SECONDS
        return job


async def heartbeat(database: Database, claim: BenchmarkJob) -> None:
    while True:
        await asyncio.sleep(LEASE_SECONDS / 3)
        async with owned_job(database, claim) as (_, job):
            job.lease_until = now() + LEASE_SECONDS


async def checkpoint(
    database: Database,
    claim: BenchmarkJob,
    policy: str,
    ordinal: int,
) -> tuple[BenchmarkCheckpoint, bool]:
    async with owned_job(database, claim) as (session, _):
        row = await session.get(BenchmarkCheckpoint, (claim.id, policy, ordinal))
        if row:
            return row, False
        row = BenchmarkCheckpoint(
            job=claim.id,
            policy=policy,
            ordinal=ordinal,
            request_id=uuid4().hex,
            started=now(),
        )
        session.add(row)
        return row, True


async def save_checkpoint(
    database: Database,
    claim: BenchmarkJob,
    unit: BenchmarkCheckpoint,
    result: dict,
) -> None:
    async with owned_job(database, claim) as (session, _):
        row = await session.get(BenchmarkCheckpoint, (unit.job, unit.policy, unit.ordinal))
        if row and row.completed is None:
            unit.completed = row.completed = now()
            row.result = result


async def live_run(g: Gateway, claim: BenchmarkJob, spec: Experiment) -> dict:
    cases = experiment_cases(spec)
    pool = asyncio.Semaphore(spec.concurrency)
    catalog = await g.db.catalog(claim.tenant, "model", "provider")
    if claim.catalog_revision != benchmark_catalog_revision(catalog, spec.models):
        raise GatewayError(409, "experiment_catalog_changed", "Live benchmark catalog changed")

    async def trial(policy: str, index: int) -> tuple[dict, float, float]:
        case = cases[index % len(cases)]
        async with pool:
            unit, new = await checkpoint(g.db, claim, policy, index)
            if unit.result is not None and unit.completed is not None:
                return unit.result, unit.started, unit.completed

            answer: str | None = None
            elapsed = 0.0
            outcome = "interrupted"
            if new:
                async with g.db.session() as session:
                    access = await session.get(AccessKey, claim.id)
                    tenant = await session.get(Tenant, claim.tenant)
                if not access or access.revoked or not tenant:
                    raise GatewayError(
                        409, "benchmark_access_revoked", "Benchmark access has been revoked"
                    )
                key = InferenceKey(
                    claim.tenant,
                    claim.id,
                    KeySpec.model_validate(access.data),
                    TenantSpec.model_validate(tenant.data),
                )
                request = Chat(
                    model="auto:" + policy,
                    messages=[Message(role="user", content=case.prompt)],
                    stream=spec.stream,
                    max_completion_tokens=spec.max_tokens,
                    mesh=MeshOptions(seed=spec.seed + index),
                )
                clock = asyncio.get_running_loop().time
                started = clock()
                parts = []
                try:
                    async with aclosing(
                        g.run(key, request, unit.request_id, benchmark=claim)
                    ) as events:
                        async for frame in events:
                            choices = frame.get("choices") or []
                            if choices:
                                message = (
                                    choices[0].get("delta" if spec.stream else "message") or {}
                                )
                                if isinstance(content := message.get("content"), str):
                                    parts.append(content)
                    outcome = "success"
                    answer = "".join(parts)
                except GatewayError as exc:
                    if exc.code in {"experiment_lease_lost", "experiment_catalog_changed"}:
                        if exc.code == "experiment_lease_lost":
                            raise LeaseLost from exc
                        raise
                    outcome = exc.code
                elapsed = (clock() - started) * 1000

            async with g.db.session() as session:
                record = await session.get(RequestLog, unit.request_id)
                attempts = list(
                    await session.scalars(
                        select(Attempt)
                        .where(Attempt.request == unit.request_id)
                        .order_by(Attempt.created)
                    )
                )
            # Use persisted billing even if the gateway was stopped before it wrote the request log.
            attempt_rows = [
                {
                    **attempt.data,
                    "id": attempt.id,
                    "provider": attempt.provider,
                    "model": attempt.model,
                    "status": attempt.data.get("status", attempt.status),
                    "cost": str(attempt.amount),
                    "cost_source": attempt.status,
                }
                for attempt in attempts
            ]
            detail = {
                **(record.data if record else {}),
                "status": record.status
                if record and record.status not in {"active", "cancelled"}
                else outcome,
                "attempts": attempt_rows,
                "total_cost": str(sum((a.amount for a in attempts), Decimal(0))),
            }
            row = measurement_row(
                index, detail, elapsed or (record.latency_ms if record else 0) or 0, answer, case
            )
            row["request_id"] = unit.request_id
            row["resumed"] = not new
            await save_checkpoint(g.db, claim, unit, row)
            return row, unit.started, unit.completed or now()

    results = []
    for policy in dict.fromkeys(spec.policies):
        outcomes = await asyncio.gather(
            *(trial(policy, index) for index in range(spec.workload)),
            return_exceptions=True,
        )
        group = []
        for outcome in outcomes:
            if isinstance(outcome, BaseException):
                raise outcome
            group.append(outcome)
        duration = max(row[2] for row in group) - min(row[1] for row in group)
        results.append(summarize(policy, [row[0] for row in group], duration))
    report = benchmark_report(spec, results, "SQLite" if g.db.sqlite else "PostgreSQL")
    report["models"] = [
        {
            "id": id,
            "provider_kind": catalog["provider"][catalog["model"][id]["provider"]]["kind"],
            **{
                field: catalog["model"][id].get(field)
                for field in (
                    "provider",
                    "upstream",
                    "pricing_version",
                    "effective_at",
                    "context_window",
                    "input_price",
                    "output_price",
                    "cached_input_price",
                )
            },
        }
        for id in spec.models
    ]
    async with g.db.session() as session:
        amounts = await g.db.usage_amounts(
            session,
            Attempt.tenant == claim.tenant,
            Attempt.key == claim.id,
        )
    report["spending"] = {
        "limit": str(claim.spending_limit),
        **{name: str(value) for name, value in amounts.items()},
        "remaining": str(
            max(Decimal(0), (claim.spending_limit or Decimal(0)) - sum(amounts.values()))
        ),
    }
    return report


async def run_claim(g: Gateway, claim: BenchmarkJob) -> dict:
    payload = g.config.cipher().decrypt((claim.payload or "").encode())
    spec = Experiment.model_validate_json(payload)
    if spec.mode == "live":
        return await live_run(g, claim, spec)

    results = []
    for policy in dict.fromkeys(spec.policies):
        unit, _ = await checkpoint(g.db, claim, policy, -1)
        if unit.result is not None:
            results.append(unit.result)
            continue
        result = (await measurements(spec.model_copy(update={"policies": [policy]})))["results"][0]
        await save_checkpoint(g.db, claim, unit, result)
        results.append(result)
    return benchmark_report(spec, results)


async def execute(g: Gateway, claim: BenchmarkJob) -> None:
    work = asyncio.create_task(run_claim(g, claim))
    keepalive = asyncio.create_task(heartbeat(g.db, claim))
    try:
        done, _ = await asyncio.wait((work, keepalive), return_when=asyncio.FIRST_COMPLETED)
        if keepalive in done:
            await keepalive
        report = await work
        async with owned_job(g.db, claim) as (session, job):
            await finish(session, job, report)
    except LeaseLost:
        pass
    except (SQLAlchemyError, RedisError) as exc:
        logger.warning("Benchmark %s will resume after %s", claim.id, type(exc).__name__)
    except Exception as exc:
        logger.error("Benchmark %s failed (%s)", claim.id, type(exc).__name__)
        error = str(exc) if isinstance(exc, GatewayError) else "Benchmark execution failed"
        try:
            async with owned_job(g.db, claim) as (session, job):
                await finish(session, job, error=error)
        except LeaseLost:
            pass
    finally:
        work.cancel()
        keepalive.cancel()
        await asyncio.gather(work, keepalive, return_exceptions=True)
        async with job_transaction(g.db) as session:
            await session.execute(
                update(BenchmarkJob)
                .where(
                    BenchmarkJob.id == claim.id,
                    BenchmarkJob.lease_owner == claim.lease_owner,
                    BenchmarkJob.status == "running",
                )
                .values(status="queued", lease_owner=None, lease_until=0)
            )


async def worker(g: Gateway) -> None:
    while True:
        try:
            claim = await claim_next(g.db)
            if claim:
                await execute(g, claim)
        except (SQLAlchemyError, RedisError) as exc:
            logger.warning("Benchmark queue unavailable (%s)", type(exc).__name__)
        await asyncio.sleep(POLL_SECONDS)


def public_job(job: BenchmarkJob) -> dict:
    value = {
        "id": job.id,
        "mode": job.mode,
        "simulated": job.mode == "mock",
        "status": job.status,
        "created_at": iso(job.created),
        "started_at": iso(job.started),
        "completed_at": iso(job.completed),
    }
    if job.error:
        value["error"] = job.error
    if job.spending_limit is not None:
        value["budget"] = str(job.spending_limit)
    return value


def legacy_job(id: str, value: dict) -> dict:
    result = {**value, "id": id, "mode": "mock"}
    if result["status"] == "running":
        result["status"] = "interrupted"
        result["error"] = "Benchmark was created before persistent jobs were available"
    return result


@router.get("")
async def experiments(request: Request, pr: Reader):
    g = gateway(request)
    async with g.db.session() as session:
        jobs = await session.scalars(
            select(BenchmarkJob)
            .where(
                BenchmarkJob.tenant == pr.tenant,
            )
            .order_by(BenchmarkJob.created.desc())
            .limit(100)
        )
        items = [public_job(job) for job in jobs]
    legacy = (await g.db.catalog(pr.tenant, "experiment"))["experiment"]
    items.extend(legacy_job(id, value) for id, value in legacy.items())
    return [
        {k: v for k, v in item.items() if k != "report"}
        for item in sorted(items, key=lambda item: item["created_at"], reverse=True)[:100]
    ]


@router.post("", status_code=202)
async def launch(request: Request, spec: Experiment, pr: Admin):
    g: Gateway = gateway(request)
    id = uuid4().hex
    created = now()
    job = BenchmarkJob(
        id=id,
        tenant=pr.tenant,
        mode=spec.mode,
        status="queued",
        created=created,
        expires=created + JOB_TTL,
    )
    catalog = (
        await g.db.catalog(pr.tenant, "project", "model", "provider") if spec.mode == "live" else {}
    )
    internal_key = None
    async with g.db.write(pr.tenant) as session:
        active = await session.scalar(
            select(BenchmarkJob.id)
            .where(
                BenchmarkJob.tenant == pr.tenant,
                BenchmarkJob.status.in_(ACTIVE),
            )
            .limit(1)
        )
        if active:
            raise GatewayError(409, "experiment_active", "A workspace experiment is already active")
        if spec.mode == "live":
            if spec.project not in catalog["project"]:
                raise GatewayError(404, "not_found", "Benchmark project was not found")
            for model_id in spec.models:
                data = catalog["model"].get(model_id)
                provider_data = catalog["provider"].get(data["provider"]) if data else None
                if not data or not provider_data:
                    raise GatewayError(400, "benchmark_model", "Select registered live chat models")
                model = ModelSpec.model_validate(data)
                provider = ProviderSpec.model_validate(provider_data)
                if (
                    not model.enabled
                    or not provider.enabled
                    or provider.kind == "mock"
                    or not model.chat
                    or (spec.stream and not model.streaming)
                    or model.output_limit < spec.max_tokens
                    or model.effective_at.timestamp() > created
                ):
                    raise GatewayError(
                        400, "benchmark_model", f"Model {model_id} cannot run this live benchmark"
                    )
                if not provider.local and (model.input_price <= 0 or model.output_price <= 0):
                    raise GatewayError(
                        400,
                        "benchmark_price",
                        f"Model {model_id} needs positive input and output pricing",
                    )
            job.catalog_revision = benchmark_catalog_revision(catalog, spec.models)
            job.spending_limit = Decimal(spec.budget or "0")
            key = KeySpec(
                label="Benchmark " + id[:8],
                project=spec.project,
                models=spec.models,
                concurrency=spec.concurrency,
            )
            internal_key = AccessKey(
                id=id,
                tenant=pr.tenant,
                digest=g.config.digest("benchmark", id),
                data=key.model_dump(mode="json"),
            )
        # Keep queued prompts and reference answers encrypted until the job finishes.
        payload = spec.model_dump_json(exclude={"failure"} if spec.mode == "live" else None)
        job.payload = g.config.cipher().encrypt(payload.encode()).decode()
        retired = list(
            await session.scalars(
                select(BenchmarkJob.id)
                .where(
                    BenchmarkJob.tenant == pr.tenant,
                    BenchmarkJob.status.not_in(ACTIVE),
                )
                .order_by(BenchmarkJob.created.desc())
                .offset(99)
            )
        )
        if retired:
            await session.execute(
                delete(BenchmarkCheckpoint).where(BenchmarkCheckpoint.job.in_(retired))
            )
            await session.execute(
                delete(AccessKey).where(AccessKey.tenant == pr.tenant, AccessKey.id.in_(retired))
            )
            await session.execute(delete(BenchmarkJob).where(BenchmarkJob.id.in_(retired)))
        session.add(job)
        if internal_key is not None:
            session.add(internal_key)
        audit(session, pr.tenant, pr.username, "benchmark.run " + id)
    return public_job(job)


@router.get("/{id}")
async def experiment(
    request: Request,
    id: str,
    pr: Reader,
    format: Literal["json", "csv"] = "json",
):
    g = gateway(request)
    async with g.db.session() as session:
        job = await session.get(BenchmarkJob, id)
        if job and job.tenant == pr.tenant:
            row = public_job(job)
            if job.report is not None:
                row["report"] = job.report
        else:
            data = await g.db.get(pr.tenant, "experiment", id)
            if data is None:
                raise GatewayError(404, "not_found", "Experiment was not found")
            row = legacy_job(id, data)
    if format == "csv":
        if "report" not in row:
            raise GatewayError(409, "experiment_pending", "A completed report is required")
        return csv_response(
            [
                {k: v for k, v in result.items() if k != "raw"}
                for result in row["report"]["results"]
            ],
            "modelmesh-benchmark.csv",
        )
    return row
