import asyncio
import json
import os
import platform
import tempfile
import time
from pathlib import Path
from typing import Literal
from uuid import uuid4

import httpx
from fastapi import APIRouter, Request
from pydantic import Field
from sqlalchemy import select

from .admin import Admin, Reader, csv_response, gateway, percentile
from .config import Settings
from .database import Base, Database, Record, now
from .schema import MockOptions, Strict
from .security import GatewayError, audit, iso

router = APIRouter(prefix="/admin/benchmarks")
STRATEGIES = ("round-robin", "cheapest", "fastest", "balanced", "adaptive")


class DatasetRow(Strict):
    prompt: str = Field(min_length=1, max_length=4000)
    expected: str | None = Field(None, max_length=4000)
    evaluation: Literal["exact", "json", "classification", "math"] = "exact"


class Experiment(Strict):
    workload: int = Field(12, ge=2, le=500)
    concurrency: int = Field(2, ge=1, le=100)
    seed: int = 42
    policies: list[Literal["round-robin", "cheapest", "fastest", "balanced", "adaptive"]] = Field(
        default=["round-robin", "cheapest", "fastest", "balanced", "adaptive"],
        min_length=1,
        max_length=5,
    )
    dataset: list[DatasetRow] = Field(default_factory=list, max_length=250)
    failure: MockOptions = Field(default_factory=MockOptions)
    recovery: bool = False
    stream: bool = False
    budget: str | None = Field(None, pattern=r"^\d{1,6}(\.\d{1,8})?$")


async def measurements(spec: Experiment):
    import secrets
    from decimal import Decimal, InvalidOperation

    from .app import create_app

    cases = spec.dataset or [
        DatasetRow(
            prompt="Return the fixed benchmark response.", expected="ModelMesh mock response."
        )
    ]
    groups = []
    for strategy in dict.fromkeys(spec.policies):
        with tempfile.TemporaryDirectory(prefix="modelmesh-bench-") as folder:
            settings = Settings(
                env="test",
                demo=True,
                secret=secrets.token_urlsafe(40),
                admin_password=secrets.token_urlsafe(32),
                database_url="sqlite+aiosqlite:///" + Path(folder, "benchmark.db").as_posix(),
                deadline_seconds=8,
            )
            isolated = Database(settings.database_url)
            async with isolated.engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
            await isolated.engine.dispose()
            app = create_app(settings)
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://benchmark"
                ) as client,
            ):
                session = await client.post(
                    "/admin/session",
                    json={
                        "username": settings.admin_user,
                        "password": settings.admin_password,
                    },
                )
                session.raise_for_status()
                auth = {"Authorization": "Bearer " + session.json()["token"]}
                key = await client.post(
                    "/admin/keys",
                    headers=auth,
                    json={
                        "label": "Benchmark",
                        "allow_mock": True,
                        "rpm": 10_000,
                        "tpm": 100_000_000,
                        "concurrency": spec.concurrency,
                    },
                )
                key.raise_for_status()
                headers = {"Authorization": "Bearer " + key.json()["key"]}
                original = (await client.get("/admin/providers", headers=auth)).json()
                fast = next(p for p in original if p["id"] == "mock-fast")
                fast = {k: fast[k] for k in ("kind", "label", "local", "private", "mock")}
                fast.update(
                    mock={
                        **spec.failure.model_dump(mode="json"),
                        "seed": spec.seed,
                        "failure_for_seconds": 0,
                    },
                    retries=1,
                    timeout=2,
                    failure_threshold=1,
                    cooldown=1.0,
                    concurrency=spec.concurrency,
                )
                response = await client.put("/admin/providers/mock-fast", headers=auth, json=fast)
                response.raise_for_status()
                for id, cost in (("mock-fast", "0.60"), ("mock-steady", "0.16")):
                    body = {
                        "provider": id,
                        "upstream": id,
                        "label": id,
                        "streaming": True,
                        "latency_ms": 15 if id == "mock-fast" else 40,
                        "input_price": cost,
                        "output_price": cost,
                    }
                    response = await client.put("/admin/models/" + id, headers=auth, json=body)
                    response.raise_for_status()
                if spec.budget is not None:
                    response = await client.put(
                        "/admin/budgets/experiment",
                        headers=auth,
                        json={
                            "scope": "tenant",
                            "period": "daily",
                            "limit": spec.budget,
                        },
                    )
                    response.raise_for_status()
                pool = asyncio.Semaphore(spec.concurrency)

                async def trial(index: int):
                    case = cases[index % len(cases)]
                    async with pool:
                        started = time.perf_counter()
                        response = await client.post(
                            "/v1/chat/completions",
                            headers=headers,
                            json={
                                "model": "auto:" + strategy,
                                "messages": [{"role": "user", "content": case.prompt}],
                                "stream": spec.stream,
                                "max_tokens": 64,
                                "mesh": {"seed": spec.seed + index},
                            },
                        )
                        elapsed = (time.perf_counter() - started) * 1000
                    answer: str | None
                    if spec.stream and response.is_success:
                        parts = [
                            json.loads(line[6:])
                            for line in response.text.splitlines()
                            if line.startswith("data: ") and line != "data: [DONE]"
                        ]
                        answer = "".join(
                            choice.get("delta", {}).get("content", "")
                            for part in parts
                            for choice in part.get("choices", [])
                        )
                    else:
                        answer = (
                            response.json()["choices"][0]["message"].get("content")
                            if response.is_success
                            else None
                        )
                    inspected = await client.get(
                        "/admin/requests/" + response.headers["x-request-id"], headers=auth
                    )
                    inspected.raise_for_status()
                    detail = inspected.json()["explanation"]
                    success = detail["status"] == "success"
                    quality = None
                    if success and case.expected is not None and answer is not None:
                        try:
                            if case.evaluation == "json":
                                quality = json.loads(answer) == json.loads(case.expected)
                            elif case.evaluation == "math":
                                quality = Decimal(answer.strip()) == Decimal(case.expected.strip())
                            elif case.evaluation == "classification":
                                quality = (
                                    answer.strip().casefold() == case.expected.strip().casefold()
                                )
                            else:
                                quality = answer.strip() == case.expected.strip()
                        except (ValueError, InvalidOperation):
                            quality = False
                    attempts = detail["attempts"]
                    return {
                        "index": index,
                        "success": success,
                        "status": detail["status"],
                        "model": detail.get("selected_model"),
                        "quality": quality,
                        "cost": detail["total_cost"],
                        "latency_ms": round(elapsed, 3),
                        "ttft_ms": detail.get("ttft_ms"),
                        "overhead_ms": round(
                            max(
                                0,
                                detail["latency_ms"]
                                - sum(a.get("latency_ms", 0) for a in attempts),
                            ),
                            3,
                        ),
                        "tokens": sum(
                            (a.get("usage") or {}).get("total_tokens", 0) for a in attempts
                        ),
                        "cache": detail.get("cache"),
                        "attempts": attempts,
                    }

                started = time.perf_counter()
                halfway = spec.workload // 2 if spec.recovery else spec.workload
                raw = list(await asyncio.gather(*(trial(i) for i in range(halfway))))
                observed = (await client.get("/admin/providers", headers=auth)).json()
                health_before = next(p["circuit"] for p in observed if p["id"] == "mock-fast")
                recovery_ms = None
                if spec.recovery:
                    restore = time.perf_counter()
                    fast["mock"]["failure_rate"] = 0
                    restored = await client.put(
                        "/admin/providers/mock-fast", headers=auth, json=fast
                    )
                    restored.raise_for_status()
                    await asyncio.sleep(fast["cooldown"])
                    probe = await client.post(
                        "/v1/chat/completions",
                        headers=headers,
                        json={
                            "model": "mock-fast",
                            "messages": [{"role": "user", "content": cases[0].prompt}],
                            "max_tokens": 64,
                        },
                    )
                    observed = (await client.get("/admin/providers", headers=auth)).json()
                    health_after = next(p["circuit"] for p in observed if p["id"] == "mock-fast")
                    if health_before != "closed" and probe.is_success and health_after == "closed":
                        recovery_ms = round((time.perf_counter() - restore) * 1000, 3)
                    raw.extend(
                        await asyncio.gather(*(trial(i) for i in range(halfway, spec.workload)))
                    )
                else:
                    health_after = health_before
                duration = time.perf_counter() - started
                timings = [row["latency_ms"] for row in raw]
                labels = [row["quality"] for row in raw if row["quality"] is not None]
                groups.append(
                    {
                        "policy": strategy,
                        "requests": len(raw),
                        "successes": sum(row["success"] for row in raw),
                        "success_rate": sum(row["success"] for row in raw) / len(raw),
                        "requests_per_second": round(len(raw) / duration, 3),
                        "p50_ms": percentile(timings, 0.5),
                        "p95_ms": percentile(timings, 0.95),
                        "p99_ms": percentile(timings, 0.99),
                        "overhead_p95_ms": percentile([r["overhead_ms"] for r in raw], 0.95),
                        "ttft_p95_ms": percentile(
                            [r["ttft_ms"] for r in raw if r["ttft_ms"] is not None], 0.95
                        ),
                        "tokens": sum(row["tokens"] for row in raw),
                        "estimated_cost": str(
                            sum((Decimal(row["cost"]) for row in raw), Decimal(0))
                        ),
                        "fallbacks": sum(
                            len({a["model"] for a in row["attempts"] if "id" in a}) > 1
                            for row in raw
                        ),
                        "quality": sum(labels) / len(labels) if labels else None,
                        "evaluated": len(labels),
                        "circuit_before_recovery": health_before,
                        "circuit_after_recovery": health_after,
                        "recovery_ms": recovery_ms,
                        "raw": raw,
                    }
                )
    return {
        "simulated": True,
        "configuration": spec.model_dump(mode="json", exclude={"dataset"}),
        "dataset": {"cases": len(cases), "custom": bool(spec.dataset)},
        "environment": {
            "platform": platform.platform(),
            "python": platform.python_version(),
            "cpus": os.cpu_count(),
            "transport": "in-process ASGI",
            "database": "SQLite",
        },
        "method": "Independent mock catalog and state per policy. Identical case order and seeds. Recovery probe is excluded from results; elapsed throughput includes phase changes and inspection. Concurrent scheduling affects routing and timings.",
        "results": groups,
    }


@router.get("")
async def experiments(request: Request, pr: Reader):
    rows = (await gateway(request).db.catalog(pr.tenant, "experiment"))["experiment"]
    return [
        {"id": id, **{k: v for k, v in row.items() if k != "report"}}
        for id, row in sorted(rows.items(), key=lambda pair: pair[1]["created_at"], reverse=True)[
            :100
        ]
    ]


@router.post("", status_code=202)
async def launch(request: Request, spec: Experiment, pr: Admin):
    g = gateway(request)
    id = uuid4().hex
    status = {"status": "running", "created_at": iso(now()), "simulated": True}
    async with g.db.write(pr.tenant) as db:
        rows = list(
            await db.scalars(
                select(Record).where(Record.tenant == pr.tenant, Record.kind == "experiment")
            )
        )
        if any(
            item.data["status"] == "running" and now() - item.data["started"] < 3600
            for item in rows
        ):
            raise GatewayError(
                409, "experiment_active", "A workspace experiment is already running"
            )
        if len(rows) >= 100:
            oldest = min(rows, key=lambda row: row.data["created_at"])
            await db.delete(oldest)
        db.add(
            Record(tenant=pr.tenant, kind="experiment", id=id, data={**status, "started": now()})
        )
        audit(db, pr.tenant, pr.username, "benchmark.run " + id)

    async def execute():
        result = {"status": "interrupted"}
        try:
            async with asyncio.timeout(3600):
                result = {"status": "complete", "report": await measurements(spec)}
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            import logging

            logging.getLogger("modelmesh").error("Benchmark %s failed (%s)", id, type(exc).__name__)
            result = {"status": "failed", "error": f"Experiment failed ({type(exc).__name__})"}
        finally:
            async with g.db.write(pr.tenant) as db:
                row = await db.get(Record, (pr.tenant, "experiment", id))
                if row:
                    row.data = {**row.data, **result, "completed_at": iso(now())}

    task = asyncio.create_task(execute())
    g.jobs.add(task)
    task.add_done_callback(g.jobs.discard)
    return {"id": id, **status}


@router.get("/{id}")
async def experiment(
    request: Request, id: str, pr: Reader, format: Literal["json", "csv"] = "json"
):
    row = await gateway(request).db.get(pr.tenant, "experiment", id)
    if not row:
        raise GatewayError(404, "not_found", "Experiment was not found")
    if row["status"] == "running" and now() - row["started"] >= 3600:
        row = {**row, "status": "interrupted"}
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
    return {"id": id, **row}
