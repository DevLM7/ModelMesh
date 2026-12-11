import argparse
import asyncio
import json
import math
import os
import platform
import secrets
import time
from collections import Counter
from pathlib import Path

import httpx
from modelmesh.app import create_app
from modelmesh.config import Settings
from modelmesh.database import Base, Database
from redis.asyncio import Redis
from sqlalchemy import inspect


async def run(output: Path) -> None:
    database_url = os.environ["MM_LOAD_DATABASE"]
    redis_url = os.environ["MM_LOAD_REDIS"]
    if not database_url.startswith("postgresql+asyncpg://"):
        raise ValueError("MM_LOAD_DATABASE must point to disposable PostgreSQL via asyncpg")
    async with Redis.from_url(redis_url) as redis:
        if await redis.dbsize():
            raise ValueError("MM_LOAD_REDIS must point to an empty disposable Redis database")
    settings = Settings(
        env="test",
        database_url=database_url,
        redis_url=redis_url,
        secret=secrets.token_urlsafe(42),
        admin_password=secrets.token_urlsafe(36),
        demo=True,
        deadline_seconds=120,
    )
    isolated = Database(settings.database_url)
    try:
        async with isolated.engine.begin() as connection:
            tables = await connection.run_sync(lambda sync: inspect(sync).get_table_names())
            if tables:
                raise ValueError("Use an empty disposable PostgreSQL database for the burst")
            await connection.run_sync(Base.metadata.create_all)
    finally:
        await isolated.engine.dispose()
    app = create_app(settings)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://gateway-load",
        ) as client,
    ):
        login = await client.post(
            "/admin/session", json={"username": "admin", "password": settings.admin_password}
        )
        login.raise_for_status()
        admin = {"Authorization": "Bearer " + login.json()["token"]}
        (
            await client.put(
                "/admin/settings",
                headers=admin,
                json={
                    "label": "Load workspace",
                    "rpm": 100000,
                    "tpm": 100_000_000,
                    "concurrency": 600,
                },
            )
        ).raise_for_status()
        (
            await client.put(
                "/admin/providers/mock-fast",
                headers=admin,
                json={
                    "label": "Isolated mock",
                    "kind": "mock",
                    "concurrency": 600,
                    "mock": {"latency_ms": 15},
                },
            )
        ).raise_for_status()
        issued = await client.post(
            "/admin/keys",
            headers=admin,
            json={
                "label": "Load key",
                "allow_mock": True,
                "rpm": 100000,
                "tpm": 100_000_000,
                "concurrency": 600,
            },
        )
        issued.raise_for_status()
        headers = {"Authorization": "Bearer " + issued.json()["key"]}
        gate = asyncio.Event()

        async def trial(index):
            payload = {
                "model": "mock-fast",
                "max_tokens": 32,
                "messages": [{"role": "user", "content": "Load test"}],
            }
            await gate.wait()
            begin = time.perf_counter()
            try:
                response = await asyncio.wait_for(
                    client.post("/v1/chat/completions", headers=headers, json=payload), timeout=105
                )
                elapsed = (time.perf_counter() - begin) * 1000
                failure = None
                if not response.is_success:
                    try:
                        failure = response.json()["error"]["code"]
                    except (ValueError, KeyError):
                        failure = "http_" + str(response.status_code)
                return {
                    "request": index,
                    "status": response.status_code,
                    "error": failure,
                    "latency_ms": round(elapsed, 3),
                }
            except TimeoutError:
                return {
                    "request": index,
                    "status": 0,
                    "error": "client_deadline",
                    "latency_ms": round((time.perf_counter() - begin) * 1000, 3),
                }

        tasks = [asyncio.create_task(trial(index)) for index in range(500)]
        await asyncio.sleep(0)
        begin = time.perf_counter()
        gate.set()
        results = list(await asyncio.gather(*tasks))
        elapsed = time.perf_counter() - begin
        counts = Counter(row["status"] for row in results)
        successful = sorted(row["latency_ms"] for row in results if row["status"] == 200)
        report = {
            "environment": {
                "platform": platform.platform(),
                "python": platform.python_version(),
                "cpus": os.cpu_count(),
                "transport": "in-process ASGI",
                "database": "PostgreSQL",
                "coordination": "Redis",
            },
            "offered_concurrency": 500,
            "mock_latency_ms": 15,
            "elapsed_seconds": round(elapsed, 3),
            "status_counts": counts,
            "successful_requests_per_second": round(len(successful) / elapsed, 3),
            "successful_p95_ms": successful[math.ceil(0.95 * len(successful)) - 1]
            if successful
            else None,
            "failure_counts": Counter(row["error"] for row in results if row["error"]),
            "raw": results,
        }
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({k: v for k, v in report.items() if k != "raw"}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Send 500 concurrent mock requests using disposable PostgreSQL and Redis services."
    )
    parser.add_argument("--output", type=Path, required=True)
    asyncio.run(run(parser.parse_args().output))
