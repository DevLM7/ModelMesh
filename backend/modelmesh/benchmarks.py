import asyncio
import json
import os
import platform
import tempfile
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Literal

import httpx
from pydantic import Field, model_validator

from .admin import percentile
from .config import Settings
from .database import Base, Database
from .schema import MockOptions, Slug, Strict


class DatasetRow(Strict):
    prompt: str = Field(min_length=1, max_length=4000)
    expected: str | None = Field(None, max_length=4000)
    evaluation: Literal["exact", "json", "classification", "math"] = "exact"


class Experiment(Strict):
    mode: Literal["mock", "live"] = "mock"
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
    models: list[Slug] = Field(default_factory=list, max_length=25)
    project: Slug = "default"
    max_tokens: int = Field(64, ge=1, le=4096)

    @model_validator(mode="after")
    def validate_mode(self):
        if self.mode == "live":
            if not self.budget or Decimal(self.budget) <= 0:
                raise ValueError("A positive USD spending limit is required for a live benchmark")
            if not self.models or len(set(self.models)) != len(self.models):
                raise ValueError("Select at least one unique live model")
            if self.recovery or "failure" in self.model_fields_set:
                raise ValueError("Failure injection is available only in mock benchmarks")
        elif self.models or self.project != "default":
            raise ValueError("Mock benchmarks use an isolated catalog and workspace")
        return self


async def measurements(spec: Experiment):
    import secrets

    from .app import create_app

    if spec.mode != "mock":
        raise ValueError("Live benchmarks must be submitted through the gateway")
    cases = experiment_cases(spec)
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
            app = create_app(settings, benchmark_worker=False)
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
                                "max_tokens": spec.max_tokens,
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
                    return measurement_row(index, detail, elapsed, answer, case)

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
                            "max_tokens": spec.max_tokens,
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
                groups.append(
                    summarize(strategy, raw, duration)
                    | {
                        "circuit_before_recovery": health_before,
                        "circuit_after_recovery": health_after,
                        "recovery_ms": recovery_ms,
                    }
                )
    return benchmark_report(spec, groups)


def experiment_cases(spec: Experiment) -> list[DatasetRow]:
    return spec.dataset or [
        DatasetRow(prompt="Reply with OK.", expected="OK")
        if spec.mode == "live"
        else DatasetRow(
            prompt="Return the fixed benchmark response.", expected="ModelMesh mock response."
        )
    ]


def measurement_row(
    index: int, detail: dict, elapsed: float, answer: str | None, case: DatasetRow
) -> dict:
    success = detail.get("status") == "success"
    quality = None
    if success and case.expected is not None and answer is not None:
        try:
            if case.evaluation == "json":
                quality = json.loads(answer) == json.loads(case.expected)
            elif case.evaluation == "math":
                quality = Decimal(answer.strip()) == Decimal(case.expected.strip())
            elif case.evaluation == "classification":
                quality = answer.strip().casefold() == case.expected.strip().casefold()
            else:
                quality = answer.strip() == case.expected.strip()
        except (ValueError, InvalidOperation):
            quality = False
    attempts = detail.get("attempts", [])
    return {
        "index": index,
        "success": success,
        "status": detail.get("status", "interrupted"),
        "model": detail.get("selected_model"),
        "quality": quality,
        "cost": detail.get("total_cost", "0"),
        "latency_ms": round(elapsed, 3),
        "ttft_ms": detail.get("ttft_ms"),
        "overhead_ms": round(
            max(
                0,
                detail.get("latency_ms", 0) - sum(a.get("latency_ms", 0) for a in attempts),
            ),
            3,
        ),
        "tokens": sum((a.get("usage") or {}).get("total_tokens", 0) for a in attempts),
        "cache": detail.get("cache"),
        "attempts": attempts,
    }


def summarize(strategy: str, raw: list[dict], duration: float) -> dict:
    timings = [row["latency_ms"] for row in raw if row["status"] != "interrupted"]
    labels = [row["quality"] for row in raw if row["quality"] is not None]
    charged = {
        source: str(
            sum(
                (
                    Decimal(attempt["cost"])
                    for row in raw
                    for attempt in row["attempts"]
                    if attempt.get("cost_source") == source
                ),
                Decimal(0),
            )
        )
        for source in ("actual", "estimated", "reserved")
    }
    successes = sum(row["success"] for row in raw)
    return {
        "policy": strategy,
        "requests": len(raw),
        "successes": successes,
        "success_rate": successes / len(raw),
        "requests_per_second": round(len(raw) / duration, 3) if duration > 0 else None,
        "p50_ms": percentile(timings, 0.5),
        "p95_ms": percentile(timings, 0.95),
        "p99_ms": percentile(timings, 0.99),
        "overhead_p95_ms": percentile(
            [r["overhead_ms"] for r in raw if r["status"] != "interrupted"], 0.95
        ),
        "ttft_p95_ms": percentile([r["ttft_ms"] for r in raw if r["ttft_ms"] is not None], 0.95),
        "tokens": sum(row["tokens"] for row in raw),
        "reported_cost": charged["actual"],
        "estimated_cost": charged["estimated"],
        "reserved_cost": charged["reserved"],
        "fallbacks": sum(
            len({a["model"] for a in row["attempts"] if "id" in a}) > 1 for row in raw
        ),
        "quality": sum(labels) / len(labels) if labels else None,
        "evaluated": len(labels),
        "raw": raw,
    }


def benchmark_report(spec: Experiment, groups: list[dict], database: str = "SQLite") -> dict:
    simulated = spec.mode == "mock"
    return {
        "simulated": simulated,
        "configuration": spec.model_dump(
            mode="json", exclude={"dataset", *({"failure"} if not simulated else set())}
        ),
        "dataset": {"cases": len(experiment_cases(spec)), "custom": bool(spec.dataset)},
        "environment": {
            "platform": platform.platform(),
            "python": platform.python_version(),
            "cpus": os.cpu_count(),
            "transport": "in-process ASGI" if simulated else "gateway with live upstream calls",
            "database": database,
        },
        "method": (
            "Independent mock catalog and state per policy. Identical case order and seeds. Recovery probe is excluded from results; elapsed throughput includes phase changes and inspection. Concurrent scheduling affects routing and timings."
            if simulated
            else "Live providers share production routing state. Policies use identical cases. Elapsed throughput includes restart gaps, and interrupted samples are never replayed and are excluded from latency percentiles."
        ),
        "results": groups,
    }
