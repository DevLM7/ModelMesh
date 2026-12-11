import asyncio
import os
from uuid import uuid4

import httpx
import pytest
from modelmesh.app import create_app
from modelmesh.config import Settings
from modelmesh.database import Base, Database, Tenant
from modelmesh.schema import TenantSpec
from modelmesh.semantic import SemanticCache


async def test_two_gateways_share_database_budgets_and_redis():
    database_url = os.getenv("MM_TEST_DATABASE_URL")
    redis_url = os.getenv("MM_TEST_REDIS_URL")
    if not database_url or not redis_url:
        pytest.skip("PostgreSQL and Redis URLs are required for replica integration")

    from conftest import PASSWORD, Harness
    from modelmesh.schema import Chat
    from modelmesh.security import authenticate_key

    cfg = Settings(
        env="test",
        database_url=database_url,
        redis_url=redis_url,
        secret=uuid4().hex + uuid4().hex,
        admin_password=PASSWORD,
        demo=True,
    )
    store = Database(database_url)
    async with store.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    await store.engine.dispose()
    first, second = create_app(cfg), create_app(cfg)
    try:
        async with (
            first.router.lifespan_context(first),
            second.router.lifespan_context(second),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=first), base_url="http://first"
            ) as a,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=second), base_url="http://second"
            ) as b,
        ):
            x, y = Harness(first, a), Harness(second, b)
            admin = await x.login()
            assert (await b.get("/admin/session", headers=admin)).is_success
            await x.put(
                admin,
                "models",
                "mock-fast",
                provider="mock-fast",
                upstream="fast",
                label="fast",
                input_price="10",
                output_price="10",
            )
            await x.put(
                admin,
                "providers",
                "mock-fast",
                label="slow",
                kind="mock",
                mock={"latency_ms": 150, "output_tokens": 100, "input_tokens": 10},
            )
            await x.put(admin, "budgets", "day", period="daily", scope="tenant", limit="0.0022")
            _, key = await x.key(admin, models=["mock-fast"], rpm=2)
            results = await asyncio.gather(
                *(
                    (x if i % 2 else y).chat(key, model="mock-fast", max_tokens=100)
                    for i in range(4)
                )
            )
            assert [r.status_code for r in results].count(200) == 1
            rejected = {r.json()["error"]["code"] for r in results if r.status_code == 429}
            assert rejected == {"budget_exhausted", "rate_limit"}
            raw_key = key["Authorization"].split()[1]
            principal = await authenticate_key(second.state.gateway.db, cfg, raw_key)
            decision, _, _ = await second.state.gateway.route(
                principal,
                Chat.model_validate(
                    {
                        "model": "mock-fast",
                        "messages": [{"role": "user", "content": "inspect budget"}],
                        "max_tokens": 100,
                    }
                ),
                simulate=True,
            )
            assert not decision.candidates
    finally:
        async with store.engine.begin() as connection:
            await connection.run_sync(Base.metadata.drop_all)
        await store.engine.dispose()


def test_semantic_vectors_reject_nonfinite_values():
    with pytest.raises(ValueError):
        SemanticCache.vector([float("nan")])
    with pytest.raises(ValueError):
        SemanticCache.vector([0, 0, 0])
    assert SemanticCache.vector([1, 0, -1]) == "[1,0,-1]"


async def test_pgvector_similarity_expiration_and_workspace_isolation():
    url = os.getenv("MM_TEST_DATABASE_URL")
    if not url or not os.getenv("MM_TEST_PGVECTOR"):
        pytest.skip("A test PostgreSQL instance with pgvector is required")
    database = Database(url)
    async with database.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    cache = SemanticCache(database)
    try:
        await cache.initialize()
        for id in ("vector-a", "vector-b"):
            async with database.session.begin() as db:
                db.add(Tenant(id=id, data=TenantSpec(label=id).model_dump()))
        await cache.store(
            "row-1", "vector-a", "project-1", [1, 0, 0.02], 60, {"response": {"answer": "sample"}}
        )
        found = await cache.lookup("vector-a", "project-1", [1, 0, 0], 0.97)
        assert found and found["response"]["answer"] == "sample"
        assert not await cache.lookup("vector-a", "project-1", [0, 1, 0], 0.97)
        assert not await cache.lookup("vector-b", "project-1", [1, 0, 0], 0.90)
        assert not await cache.lookup("vector-a", "project-2", [1, 0, 0], 0.90)
        await cache.store("row-2", "vector-b", "project-1", [1, 0, 0], 0, {"response": {}})
        await cache.cleanup()
        assert not await cache.lookup("vector-b", "project-1", [1, 0, 0], 0.90)
    finally:
        from sqlalchemy import text

        async with database.engine.begin() as connection:
            await connection.execute(text("DROP TABLE IF EXISTS semantic_cache"))
            await connection.run_sync(Base.metadata.drop_all)
        await database.engine.dispose()
