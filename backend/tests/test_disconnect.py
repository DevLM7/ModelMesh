import asyncio
import json
from contextlib import aclosing

import pytest
from conftest import MESSAGES


@pytest.mark.parametrize("stream", [True, False])
async def test_disconnect_settles_reservation_and_releases_provider_permit(
    mesh, stream, monkeypatch
):
    admin = await mesh.login()
    _, key = await mesh.key(admin)
    await mesh.put(
        admin,
        "providers",
        "mock-fast",
        label="slow",
        kind="mock",
        concurrency=1,
        mock={"latency_ms": 1 if stream else 900, "token_delay_ms": 150},
    )
    app = mesh.app
    raw = json.dumps({"model": "mock-fast", "stream": stream, "messages": MESSAGES}).encode()
    disconnected = asyncio.Event()
    upstream_started = asyncio.Event()
    adapters = app.state.gateway.adapters
    original = adapters.run

    async def observed_dispatch(*args):
        upstream_started.set()
        async with aclosing(original(*args)) as events:
            async for event in events:
                yield event

    monkeypatch.setattr(adapters, "run", observed_dispatch)
    caller_sent = False
    head = {}
    frames = []

    async def receive():
        nonlocal caller_sent
        if not caller_sent:
            caller_sent = True
            return {"type": "http.request", "body": raw, "more_body": False}
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(event):
        if event["type"] == "http.response.start":
            head.update(dict(event["headers"]))
        elif event["type"] == "http.response.body":
            frames.append(event.get("body", b""))
            if stream and event.get("more_body"):
                disconnected.set()

    async def disconnect_before_provider_response():
        await upstream_started.wait()
        disconnected.set()

    disconnect = asyncio.create_task(disconnect_before_provider_response()) if not stream else None
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/chat/completions",
        "raw_path": b"/v1/chat/completions",
        "query_string": b"",
        "root_path": "",
        "server": ("modelmesh-test", 80),
        "client": ("127.0.0.1", 32_000),
        "headers": [
            (b"content-type", b"application/json"),
            (b"authorization", key["Authorization"].encode()),
        ],
    }
    await asyncio.wait_for(app(scope, receive, send), timeout=4)
    if disconnect:
        await disconnect
    id = head[b"x-request-id"].decode()
    response = await mesh.client.get("/admin/requests/" + id, headers=admin)
    assert response.is_success
    detail = response.json()["explanation"]
    assert detail["status"] == "cancelled"
    assert detail["attempts"][0]["status"] == "cancelled"
    assert detail["attempts"][0]["cost_source"] == "estimated"
    lease = await app.state.gateway.state.get("provider:default:mock-fast")
    assert not lease["leases"]
    if stream:
        assert b"[DONE]" not in b"".join(frames)
