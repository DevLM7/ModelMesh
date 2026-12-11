import asyncio
import json
from decimal import Decimal

import httpx
from conftest import MESSAGES, PASSWORD
from modelmesh.sdk import ModelMesh
from openai import AsyncOpenAI


async def test_official_sdk_models_chat_embedding_and_sse(mesh):
    admin = await mesh.login()
    _, key = await mesh.key(admin)
    async with AsyncOpenAI(
        base_url="http://modelmesh-test/v1",
        api_key=key["Authorization"].split()[1],
        http_client=httpx.AsyncClient(transport=httpx.ASGITransport(app=mesh.app)),
    ) as client:
        models = {model.id for model in (await client.models.list()).data}
        assert models == {"auto", "mock-fast", "mock-steady"}
        result = await client.chat.completions.create(
            model="auto", messages=MESSAGES, max_tokens=80
        )
        assert result.model == "mock-fast"
        assert result.choices[0].message.content == "ModelMesh mock response."
        sse = await client.chat.completions.create(
            model="auto", messages=MESSAGES, stream=True, stream_options={"include_usage": True}
        )
        events = [event async for event in sse]
        assert (
            "".join(chunk.choices[0].delta.content or "" for chunk in events if chunk.choices)
            == result.choices[0].message.content
        )
        assert events[-1].usage.total_tokens > 0
        embeddings = await client.embeddings.create(
            model="mock-fast", input=["one", "two"], dimensions=6
        )
        assert len(embeddings.data) == 2 and len(embeddings.data[0].embedding) == 6
        tokens = await client.embeddings.create(model="mock-fast", input=[1, 2, 3])
        assert tokens.usage.prompt_tokens == 3


async def test_authorization_and_key_revocation(mesh):
    admin = await mesh.login()
    id, key = await mesh.key(admin)
    assert (await mesh.chat(admin)).status_code == 401
    assert (await mesh.client.get("/admin/providers", headers=key)).status_code == 401
    assert (await mesh.client.delete(f"/admin/keys/{id}", headers=admin)).status_code == 204
    assert (await mesh.chat(key)).status_code == 401
    assert (await mesh.client.delete("/admin/session", headers=admin)).status_code == 204
    assert (await mesh.client.get("/admin/providers", headers=admin)).status_code == 401


async def test_workspace_roles_and_filter_isolation(mesh):
    owner = await mesh.login()
    id, key = await mesh.key(owner)
    original = await mesh.chat(key)
    assert original.is_success
    created = await mesh.client.post(
        "/admin/tenants/other",
        headers=owner,
        json={
            "settings": {"label": "Other"},
            "username": "otheradmin",
            "password": PASSWORD,
        },
    )
    assert created.status_code == 201
    admin = await mesh.login("other", "otheradmin")
    assert (await mesh.client.delete(f"/admin/keys/{id}", headers=admin)).status_code == 404
    assert (
        await mesh.client.get("/admin/requests/" + original.headers["x-request-id"], headers=admin)
    ).status_code == 404
    assert (await mesh.client.get("/admin/requests", headers=admin)).json()["data"] == []
    assert (await mesh.client.get("/admin/models", headers=admin)).json() == []
    member = await mesh.client.put(
        "/admin/members/reader", headers=admin, json={"role": "viewer", "password": PASSWORD}
    )
    assert member.is_success
    viewer = await mesh.login("other", "reader")
    assert (await mesh.client.get("/admin/providers", headers=viewer)).status_code == 200
    assert (
        await mesh.client.post("/admin/keys", headers=viewer, json={"label": "no"})
    ).status_code == 403


async def test_response_cache_requires_opt_in_is_partitioned_and_invalidates(mesh):
    owner = await mesh.login()
    _, key = await mesh.key(owner, allow_cache=True)
    assert (await mesh.inspect(owner, await mesh.chat(key)))["cache"] == "bypass"
    options = {"cache": True}
    first = await mesh.chat(key, model="mock-fast", mesh=options)
    assert (await mesh.inspect(owner, first))["cache"] == "miss"
    second = await mesh.chat(key, model="mock-fast", mesh=options)
    hit = await mesh.inspect(owner, second)
    assert hit["cache"] == "hit" and hit["attempts"] == []
    assert first.json()["id"] != second.json()["id"]
    await mesh.put(owner, "projects", "second", label="second")
    _, other_project = await mesh.key(owner, project="second", allow_cache=True)
    assert (
        await mesh.inspect(owner, await mesh.chat(other_project, model="mock-fast", mesh=options))
    )["cache"] == "miss"
    assert (await mesh.client.post("/admin/cache/default/invalidate", headers=owner)).is_success
    assert (await mesh.inspect(owner, await mesh.chat(key, model="mock-fast", mesh=options)))[
        "cache"
    ] == "miss"


async def test_capability_filter_input_validation_and_budget_explanation(mesh):
    admin = await mesh.login()
    _, key = await mesh.key(admin, models=["mock-fast"])
    invalid = await mesh.chat(key, max_tokens=8_192)
    assert invalid.status_code == 400
    explanation = await mesh.inspect(admin, invalid)
    assert any("context or output token limit" in row["reasons"] for row in explanation["rejected"])
    assert (await mesh.chat(key, temperature=1)).status_code == 400
    assert (
        await mesh.chat(key, tools=[{"type": "function", "function": {"name": "add"}}])
    ).status_code == 400
    assert (await mesh.chat(key, nonexistent_feature=True)).json()["error"][
        "code"
    ] == "validation_error"
    response = await mesh.chat(key, response_format={"type": "json_object"})
    assert json.loads(response.json()["choices"][0]["message"]["content"])["text"].startswith(
        "ModelMesh"
    )
    assert (
        await mesh.chat(key, messages=[{"role": "user", "content": "x" * 40000}])
    ).status_code == 413


async def test_retry_fallback_and_circuit_recovery(mesh):
    admin = await mesh.login()
    _, key = await mesh.key(admin)
    await mesh.put(
        admin,
        "providers",
        "mock-fast",
        label="fault",
        kind="mock",
        private=True,
        local=True,
        cooldown=0.1,
        failure_threshold=1,
        mock={"failure": "network", "failure_rate": 1},
    )
    response = await mesh.chat(key, model="auto:fastest")
    assert response.is_success and response.json()["model"] == "mock-steady"
    attempts = (await mesh.inspect(admin, response))["attempts"]
    assert [(a["model"], a["status"]) for a in attempts if "id" in a] == [
        ("mock-fast", "network"),
        ("mock-steady", "success"),
    ]
    assert any(a["status"] == "circuit_open" for a in attempts)
    await mesh.put(
        admin,
        "providers",
        "mock-fast",
        label="recover",
        kind="mock",
        private=True,
        local=True,
        cooldown=0.1,
    )
    await asyncio.sleep(0.12)
    probe = await mesh.chat(key, model="mock-fast")
    assert probe.is_success
    providers = (await mesh.client.get("/admin/providers", headers=admin)).json()
    assert next(p for p in providers if p["id"] == "mock-fast")["circuit"] == "closed"


async def test_safety_and_partial_stream_prevent_fallback(mesh):
    admin = await mesh.login()
    _, key = await mesh.key(admin)
    for failure in ("safety", "interrupted"):
        await mesh.put(
            admin,
            "providers",
            "mock-fast",
            label="fault",
            kind="mock",
            local=True,
            private=True,
            mock={"failure": failure, "failure_rate": 1},
        )
        response = await mesh.chat(key, model="auto:fastest", stream=failure == "interrupted")
        stage = await mesh.inspect(admin, response)
        assert [row["status"] for row in stage["attempts"]] == [failure]
        if failure == "safety":
            assert response.status_code == 400
        else:
            assert response.status_code == 200 and "[DONE]" not in response.text
            assert '"code": "interrupted"' in response.text


async def test_retry_bound_and_ambiguous_accounting(mesh):
    admin = await mesh.login()
    _, key = await mesh.key(admin)
    await mesh.put(
        admin,
        "providers",
        "mock-fast",
        label="fault",
        kind="mock",
        retries=2,
        failure_threshold=5,
        mock={"failure": "network", "failure_rate": 1, "latency_ms": 0},
    )
    response = await mesh.chat(key, model="mock-fast")
    assert response.status_code == 502
    details = await mesh.inspect(admin, response)
    assert [row["attempt"] for row in details["attempts"]] == [1, 2, 3]
    assert all(row["cost_source"] == "released" for row in details["attempts"])
    await mesh.put(
        admin,
        "models",
        "mock-fast",
        provider="mock-fast",
        upstream="fast",
        label="fast",
        input_price="1.2",
        output_price="2.0",
    )
    await mesh.put(
        admin,
        "providers",
        "mock-fast",
        label="fault",
        kind="mock",
        retries=2,
        mock={"failure": "outage", "failure_rate": 1, "latency_ms": 0},
    )
    details = await mesh.inspect(admin, await mesh.chat(key, model="mock-fast"))
    assert len(details["attempts"]) == 1 and details["attempts"][0]["ambiguous"]
    assert Decimal(details["attempts"][0]["cost"]) > 0


async def test_atomic_budget_and_soft_warning(mesh):
    admin = await mesh.login()
    _, key = await mesh.key(admin, models=["mock-fast"])
    await mesh.put(
        admin,
        "models",
        "mock-fast",
        provider="mock-fast",
        upstream="fast",
        label="fast",
        input_price="10",
        output_price="10",
    )
    await mesh.put(
        admin,
        "providers",
        "mock-fast",
        label="slow",
        kind="mock",
        mock={"latency_ms": 150, "output_tokens": 100, "input_tokens": 10},
    )
    await mesh.put(
        admin, "budgets", "day", period="daily", scope="tenant", limit="0.0022", hard=True
    )
    await mesh.put(
        admin,
        "budgets",
        "warn",
        period="monthly",
        scope="project",
        subject="default",
        limit="0.0001",
        hard=False,
    )
    responses = await asyncio.gather(
        *(mesh.chat(key, model="mock-fast", max_tokens=100) for _ in range(4))
    )
    assert sorted(response.status_code for response in responses) == [200, 429, 429, 429]
    balances = (await mesh.client.get("/admin/budgets", headers=admin)).json()
    day = next(row for row in balances if row["id"] == "day")
    warn = next(row for row in balances if row["id"] == "warn")
    assert Decimal(day["reserved"]) == 0 and Decimal(day["estimated"]) == Decimal("0.0011")
    assert warn["warning_reached"]
    events = await mesh.client.get("/admin/budget-events", headers=admin)
    assert events.is_success
    assert [event["budget"] for event in events.json()] == ["warn"]


async def test_test_provider_ssrf_and_credential_redaction(mesh):
    admin = await mesh.login()
    rejected = await mesh.client.put(
        "/admin/providers/internal",
        headers=admin,
        json={
            "kind": "custom",
            "label": "Internal",
            "base_url": "http://127.0.0.1:8000",
        },
    )
    assert rejected.status_code == 400 and rejected.json()["error"]["code"] == "invalid_endpoint"
    credential = "contract-provider-secret"
    cloud = await mesh.put(
        admin, "providers", "cloud", label="Cloud", kind="openai", credential=credential
    )
    assert cloud["credential_set"] and "credential" not in cloud
    assert credential not in (await mesh.client.get("/admin/providers", headers=admin)).text
    encrypted = await mesh.app.state.gateway.db.get("default", "provider", "cloud")
    assert encrypted["credential"] != credential
    assert (
        mesh.app.state.gateway.config.cipher().decrypt(encrypted["credential"]).decode()
        == credential
    )


async def test_sdk_and_rate_limit(mesh):
    admin = await mesh.login()
    _, key = await mesh.key(admin, rpm=2)
    async with ModelMesh(
        "http://modelmesh-test",
        api_key=key["Authorization"].split()[1],
        admin_token=admin["Authorization"].split()[1],
        transport=httpx.ASGITransport(app=mesh.app),
    ) as sdk:
        assert (await sdk.models())["object"] == "list"
        policy = await sdk.save_policy("custom-policy", {"strategy": "reliability"})
        assert policy["id"] == "custom-policy"
        assert (await sdk.chat("auto:custom-policy", MESSAGES))["choices"]
        assert [row async for row in sdk.stream("auto", MESSAGES)]
        rejected = await mesh.chat(key)
        assert rejected.status_code == 429 and int(rejected.headers["retry-after"]) >= 1
        assert (
            "ModelMesh mock response."
            not in (await mesh.client.get("/admin/requests", headers=admin)).text
        )
        assert "modelmesh_requests_total" in (await mesh.client.get("/metrics")).text


async def test_fallback_cost_ceiling_and_explain_without_dispatch(mesh):
    admin = await mesh.login()
    await mesh.put(
        admin,
        "models",
        "mock-fast",
        provider="mock-fast",
        upstream="fast",
        label="fast",
        input_price="10",
        output_price="10",
    )
    await mesh.put(
        admin,
        "models",
        "mock-steady",
        provider="mock-steady",
        upstream="steady",
        label="steady",
        input_price="1",
        output_price="1",
    )
    result = await mesh.client.post(
        "/admin/routing/simulate",
        headers=admin,
        json={
            "request": {
                "model": "auto",
                "messages": MESSAGES,
                "max_tokens": 32,
                "mesh": {"max_cost": "0.0005"},
            },
        },
    )
    assert result.is_success
    data = result.json()
    assert data["selected_model"] == "mock-steady"
    assert "request cost limit" in data["rejected"][0]["reasons"]
    assert (
        abs(sum(data["candidates"][0]["contributions"].values()) - data["candidates"][0]["score"])
        < 1e-9
    )
    assert (await mesh.client.get("/admin/analytics", headers=admin)).json()["total"] == 0


async def test_analytics_and_request_filters_are_observed(mesh):
    admin = await mesh.login()
    _, key = await mesh.key(admin)
    response = await mesh.chat(key)
    assert response.is_success
    id = response.headers["x-request-id"]
    query = await mesh.client.get(
        "/admin/requests", headers=admin, params={"id": id[:8], "model": "mock-fast"}
    )
    assert query.json()["data"][0]["id"] == id
    report = (await mesh.client.get("/admin/analytics", headers=admin)).json()
    assert report["total"] == 1 and report["success"] == 1 and report["tokens"]["prompt_tokens"] > 0
    exported = await mesh.client.get("/admin/requests?export=true", headers=admin)
    assert exported.headers["content-type"].startswith("text/csv")
    assert id in exported.text


async def test_workspace_cache_isolation(mesh):
    admin = await mesh.login()
    _, key = await mesh.key(admin, allow_cache=True)
    await mesh.chat(key, model="mock-fast", mesh={"cache": True})
    created = await mesh.client.post(
        "/admin/tenants/separate",
        headers=admin,
        json={
            "settings": {"label": "Separate"},
            "username": "admin",
            "password": PASSWORD,
        },
    )
    assert created.is_success
    separate = await mesh.login("separate")
    await mesh.put(separate, "policies", "balanced", cache_ttl=300)
    await mesh.put(
        separate,
        "providers",
        "mock-fast",
        label="Separate",
        kind="mock",
        local=True,
        private=True,
        mock={"response": "Separate response"},
    )
    await mesh.put(
        separate,
        "models",
        "mock-fast",
        provider="mock-fast",
        upstream="mock-fast",
        label="Separate",
    )
    _, other_key = await mesh.key(separate, allow_cache=True)
    response = await mesh.chat(other_key, model="mock-fast", mesh={"cache": True})
    assert response.json()["choices"][0]["message"]["content"] == "Separate response"
    assert (await mesh.inspect(separate, response))["cache"] == "miss"
