from uuid import uuid4

import httpx
import pytest
from modelmesh.app import create_app
from modelmesh.config import Settings
from modelmesh.database import Base, Database

PASSWORD = "temporary-test-password"
MESSAGES = [{"role": "user", "content": "Summarize connection pooling."}]


def auth(token):
    return {"Authorization": "Bearer " + token}


class Harness:
    def __init__(self, app, client):
        self.app, self.client = app, client

    async def login(self, tenant="default", username="admin"):
        response = await self.client.post(
            "/admin/session", json={"tenant": tenant, "username": username, "password": PASSWORD}
        )
        assert response.status_code == 200, response.text
        return auth(response.json()["token"])

    async def key(self, admin, **kwargs):
        response = await self.client.post(
            "/admin/keys", headers=admin, json={"label": uuid4().hex, "allow_mock": True, **kwargs}
        )
        assert response.status_code == 201, response.text
        return response.json()["id"], auth(response.json()["key"])

    async def put(self, admin, collection, id, **body):
        response = await self.client.put(f"/admin/{collection}/{id}", headers=admin, json=body)
        assert response.status_code == 200, response.text
        return response.json()

    async def chat(self, key, model="auto", **kwargs):
        return await self.client.post(
            "/v1/chat/completions",
            headers=key,
            json={"model": model, "messages": MESSAGES, **kwargs},
        )

    async def inspect(self, admin, response):
        result = await self.client.get(
            "/admin/requests/" + response.headers["x-request-id"], headers=admin
        )
        assert result.status_code == 200, result.text
        return result.json()["explanation"]


@pytest.fixture
async def mesh(tmp_path):
    settings = Settings(
        env="test",
        secret="deterministic-test-secret-value-only",
        admin_password=PASSWORD,
        database_url="sqlite+aiosqlite:///" + (tmp_path / "test.db").as_posix(),
        demo=True,
        deadline_seconds=5,
        max_body_bytes=32_768,
    )
    db = Database(settings.database_url)
    async with db.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    await db.engine.dispose()
    app = create_app(settings)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://modelmesh-test",
        ) as client,
    ):
        yield Harness(app, client)
