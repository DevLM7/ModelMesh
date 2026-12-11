import asyncio
import json
import os
from contextlib import asynccontextmanager, suppress
from decimal import Decimal

import httpx
import pytest
from conftest import PASSWORD, Harness
from modelmesh.app import create_app
from modelmesh.config import Settings
from modelmesh.database import (
    AccessKey,
    Attempt,
    Base,
    BenchmarkCheckpoint,
    BenchmarkJob,
    Database,
    RequestLog,
    now,
)
from modelmesh.experiment_jobs import LeaseLost, checkpoint, claim_next, execute, save_checkpoint


@pytest.fixture(params=["sqlite", "postgresql"])
async def benchmarks(tmp_path, request):
    if request.param == "postgresql":
        database_url = os.getenv("MM_TEST_DATABASE_URL")
        if not database_url:
            pytest.skip("A disposable PostgreSQL database is required")
    else:
        database_url = "sqlite+aiosqlite:///" + (tmp_path / "benchmark-jobs.db").as_posix()
    settings = Settings(
        env="test",
        secret="test-benchmark-encryption-key-value",
        admin_password=PASSWORD,
        database_url=database_url,
        deadline_seconds=5,
    )
    database = Database(settings.database_url)
    async with database.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)

    @asynccontextmanager
    async def gateway(upstream):
        app = create_app(settings, benchmark_worker=False)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client,
            httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as providers,
        ):
            app.state.gateway.adapters.client = providers
            yield Harness(app, client)

    try:
        yield gateway
    finally:
        if request.param == "postgresql":
            async with database.engine.begin() as connection:
                await connection.run_sync(Base.metadata.drop_all)
        await database.engine.dispose()


def upstream_result():
    return httpx.Response(
        200,
        json={
            "id": "provider-response",
            "model": "upstream-chat",
            "created": 1,
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": "OK"},
                }
            ],
            "usage": {"prompt_tokens": 128, "completion_tokens": 1, "total_tokens": 129},
        },
    )


async def configure(mesh, admin):
    await mesh.put(
        admin, "providers", "vendor", label="Vendor", kind="openai", credential="contract-test-only"
    )
    await mesh.put(
        admin,
        "models",
        "paid",
        provider="vendor",
        upstream="upstream-chat",
        label="Paid",
        input_price="1000",
        output_price="1000",
        context_window=128,
        output_limit=3,
    )


def live_spec(**changes):
    return {
        "mode": "live",
        "models": ["paid"],
        "policies": ["balanced", "fastest"],
        "workload": 3,
        "concurrency": 3,
        "max_tokens": 1,
        "budget": "0.13",
        "dataset": [{"prompt": "Reply with OK, sample-private-input", "expected": "OK"}],
        **changes,
    }


async def start(mesh, admin, **changes):
    response = await mesh.client.post("/admin/benchmarks", headers=admin, json=live_spec(**changes))
    assert response.status_code == 202, response.text
    assert response.json()["status"] == "queued"
    return response.json()["id"]


async def test_live_cap_is_shared_by_policies_and_concurrent_attempts(benchmarks):
    attempted = []

    async def upstream(request):
        assert request.url.path == "/v1/chat/completions"
        assert json.loads(request.content)["max_completion_tokens"] == 1
        attempted.append(request)
        await asyncio.sleep(0.08)
        return upstream_result()

    async with benchmarks(upstream) as mesh:
        admin = await mesh.login()
        await configure(mesh, admin)
        for changes in (
            {"budget": None},
            {"budget": "0"},
            {"models": []},
            {"failure": {"failure_rate": 1}},
        ):
            invalid = await mesh.client.post(
                "/admin/benchmarks", headers=admin, json=live_spec(**changes)
            )
            assert invalid.status_code == 400
        id = await start(mesh, admin)
        database = mesh.app.state.gateway.db
        async with database.session() as session:
            job = await session.get(BenchmarkJob, id)
            assert job.payload and "sample-private-input" not in job.payload
        claim = await claim_next(database)
        assert claim and claim.id == id
        assert await claim_next(database) is None
        await execute(mesh.app.state.gateway, claim)

        result = await mesh.client.get(f"/admin/benchmarks/{id}", headers=admin)
        result.raise_for_status()
        assert result.json()["status"] == "complete", result.text
        report = result.json()["report"]
        assert not report["simulated"]
        assert len(attempted) == 1
        assert Decimal(report["spending"]["actual"]) == Decimal("0.129")
        assert Decimal(report["spending"]["remaining"]) == Decimal("0.001")
        assert list(group["policy"] for group in report["results"]) == ["balanced", "fastest"]
        assert sum(group["successes"] for group in report["results"]) == 1
        assert (
            sum(
                row["status"] == "experiment_budget_exhausted"
                for group in report["results"]
                for row in group["raw"]
            )
            == 5
        )
        assert "sample-private-input" not in result.text
        async with database.session() as session:
            assert (await session.get(BenchmarkJob, id)).payload is None
            assert (await session.get(AccessKey, id)).revoked


async def test_restart_keeps_committed_samples_and_never_replays_in_flight_calls(benchmarks):
    seen = 0
    started = asyncio.Event()

    async def upstream(_):
        nonlocal seen
        seen += 1
        if seen == 2:
            started.set()
            await asyncio.Future()
        return upstream_result()

    async with benchmarks(upstream) as first:
        admin = await first.login()
        await configure(first, admin)
        id = await start(first, admin, policies=["balanced"], concurrency=1, budget="0.5")
        g = first.app.state.gateway
        claim = await claim_next(g.db)
        assert claim and claim.id == id
        task = asyncio.create_task(execute(g, claim))
        async with asyncio.timeout(10):
            await started.wait()
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        async with g.db.session() as session:
            completed = await session.get(BenchmarkCheckpoint, (id, "balanced", 0))
            assert completed.result["success"]
            one = await session.get(BenchmarkCheckpoint, (id, "balanced", 1))
            assert not one.result
        with pytest.raises(LeaseLost):
            await save_checkpoint(g.db, claim, one, {"status": "bad worker"})

    async with benchmarks(upstream) as second:
        admin = await second.login()
        g = second.app.state.gateway
        replacement = await claim_next(g.db)
        assert replacement and replacement.id == id
        assert replacement.lease_owner != claim.lease_owner
        await execute(g, replacement)
        result = await second.client.get(f"/admin/benchmarks/{id}", headers=admin)
        assert result.json()["status"] == "complete", result.text
        report = result.json()["report"]
        rows = report["results"][0]["raw"]
        assert [r["status"] for r in rows] == ["success", "interrupted", "success"]
        assert rows[1]["resumed"]
        assert rows[1]["request_id"] == one.request_id
        assert seen == 3
        assert Decimal(report["spending"]["estimated"]) == Decimal("0.129")


async def test_expired_claim_can_be_reclaimed_but_cannot_checkpoint(benchmarks):
    async with benchmarks(lambda _: upstream_result()) as mesh:
        admin = await mesh.login()
        response = await mesh.client.post("/admin/benchmarks", headers=admin, json={"workload": 2})
        assert response.status_code == 202
        database = mesh.app.state.gateway.db
        first = await claim_next(database)
        assert first
        async with database.write() as session:
            record = await session.get(BenchmarkJob, first.id)
            record.lease_until = now() - 1
        claims = await asyncio.gather(*(claim_next(database) for _ in range(3)))
        assert [claim.id for claim in claims if claim] == [first.id]
        with pytest.raises(LeaseLost):
            await checkpoint(database, first, "balanced", -1)


async def test_catalog_change_before_dispatch_never_contacts_provider(benchmarks):
    def upstream(_):
        pytest.fail("A job with altered prices must not dispatch")

    async with benchmarks(upstream) as mesh:
        admin = await mesh.login()
        await configure(mesh, admin)
        id = await start(mesh, admin)
        await mesh.put(
            admin,
            "models",
            "paid",
            provider="vendor",
            upstream="upstream-chat",
            label="Replacement",
            input_price="1100",
            output_price="1000",
            context_window=128,
            output_limit=3,
        )
        g = mesh.app.state.gateway
        claim = await claim_next(g.db)
        assert claim
        await execute(g, claim)
        job = (await mesh.client.get(f"/admin/benchmarks/{id}", headers=admin)).json()
        assert job["status"] == "failed"
        assert "catalog changed" in job["error"]


async def test_crash_keeps_a_durable_reservation_against_the_job_limit(benchmarks):
    def upstream(_):
        pytest.fail("The held reservation leaves too little to dispatch another sample")

    async with benchmarks(upstream) as mesh:
        admin = await mesh.login()
        await configure(mesh, admin)
        id = await start(mesh, admin, policies=["balanced"], budget="0.25")
        g = mesh.app.state.gateway
        first = await claim_next(g.db)
        assert first
        unit, _ = await checkpoint(g.db, first, "balanced", 0)
        await g.db.start_request(
            RequestLog(
                id=unit.request_id,
                tenant="default",
                project="default",
                key=id,
                created=now(),
                status="active",
                data={},
            )
        )
        ticket = Attempt(
            id="held",
            tenant="default",
            project="default",
            key=id,
            request=unit.request_id,
            created=now(),
            status="reserved",
            model="paid",
            provider="vendor",
            amount=Decimal("0.129"),
            data={},
        )
        assert await g.db.reserve(ticket, {}, benchmark_lease=first.lease_owner) is None
        async with g.db.write() as session:
            (await session.get(BenchmarkJob, id)).lease_until = now() - 1
        second = await claim_next(g.db)
        assert second
        stale = Attempt(
            id="stale",
            tenant="default",
            project="default",
            key=id,
            request=unit.request_id,
            created=now(),
            status="reserved",
            model="paid",
            provider="vendor",
            amount=Decimal("0.001"),
            data={},
        )
        assert (
            await g.db.reserve(stale, {}, benchmark_lease=first.lease_owner)
            == "experiment_lease_lost"
        )
        await execute(g, second)
        job = (await mesh.client.get(f"/admin/benchmarks/{id}", headers=admin)).json()
        assert job["status"] == "complete", job
        report = job["report"]
        assert Decimal(report["spending"]["reserved"]) == Decimal("0.129")
        assert [row["status"] for row in report["results"][0]["raw"]] == [
            "interrupted",
            "experiment_budget_exhausted",
            "experiment_budget_exhausted",
        ]
