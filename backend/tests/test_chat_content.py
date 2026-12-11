import pytest
from conftest import PASSWORD
from modelmesh.chat_content import DAY, SENSITIVE
from modelmesh.database import RequestContent, now


def content_path(response):
    response.raise_for_status()
    return "/admin/requests/" + response.headers["x-request-id"] + "/content"


def test_redactor_preserves_ordinary_text_and_masks_supported_credentials():
    fixtures = [
        "a" * 64 + "@example.test",
        "eyJ" + "a" * 700 + ".claims.signature",
        "-----BEGIN RSA " + "PRIVATE KEY-----\nexample body\n-----END RSA " + "PRIVATE KEY-----",
    ]
    assert all(SENSITIVE.sub("[redacted]", value) == "[redacted]" for value in fixtures)
    assert SENSITIVE.sub("[redacted]", "Ordinary chat text.") == "Ordinary chat text."


@pytest.mark.parametrize("stream", [False, True])
async def test_chat_capture_is_opt_in_redacted_and_scoped(mesh, stream):
    owner = await mesh.login()
    _, key = await mesh.key(owner)
    path = content_path(await mesh.chat(key, stream=stream))
    assert (await mesh.client.get(path, headers=owner)).status_code == 404

    settings = {"label": "Default", "log_chat_content": True}
    assert (await mesh.client.put("/admin/settings", headers=owner, json=settings)).is_success
    saved = await mesh.client.put("/admin/settings", headers=owner, json={"label": "Updated"})
    assert saved.json()["log_chat_content"] is True
    response = await mesh.chat(
        key,
        stream=stream,
        messages=[
            {
                "role": "user",
                "content": "Keep this. Contact person@example.test. Authorization: Bearer fake-value.",
            }
        ],
    )
    path = content_path(response)
    if stream:
        assert "[DONE]" in response.text
    result = await mesh.client.get(path, headers=owner)
    assert result.is_success, result.text
    assert result.json()["messages"] == [
        {"role": "user", "content": "Keep this. Contact [redacted]. [redacted]"}
    ]
    assert "ModelMesh mock response" in result.json()["response"]

    metadata = await mesh.client.get(path.removesuffix("/content"), headers=owner)
    assert metadata.json()["content_available"] is True
    assert "Keep this" not in metadata.text
    g = mesh.app.state.gateway
    async with g.db.session() as db:
        stored = await db.get(RequestContent, response.headers["x-request-id"])
        assert stored and "Keep this" not in stored.payload

    await mesh.put(owner, "members", "reader", role="viewer", password=PASSWORD)
    assert (
        await mesh.client.get(path, headers=await mesh.login(username="reader"))
    ).status_code == 403
    workspace = await mesh.client.post(
        "/admin/tenants/another",
        headers=owner,
        json={"settings": {"label": "Another"}, "username": "admin", "password": PASSWORD},
    )
    assert workspace.is_success
    assert (await mesh.client.get(path, headers=await mesh.login("another"))).status_code == 404


async def test_private_chats_and_expired_or_disabled_capture_are_unavailable(mesh):
    owner = await mesh.login()
    _, key = await mesh.key(owner)
    _, private_key = await mesh.key(owner, private=True)
    settings = {"label": "Default", "log_chat_content": True, "content_retention_days": 7}
    assert (await mesh.client.put("/admin/settings", headers=owner, json=settings)).is_success
    for response in (
        await mesh.chat(key, mesh={"private": True}),
        await mesh.chat(private_key),
        await mesh.chat(key, model="auto:privacy-first"),
    ):
        assert (await mesh.client.get(content_path(response), headers=owner)).status_code == 404

    first = await mesh.chat(key)
    first_path = content_path(first)
    last_path = content_path(await mesh.chat(key))
    g = mesh.app.state.gateway
    async with g.db.write("default") as db:
        stored = await db.get(RequestContent, first.headers["x-request-id"])
        assert stored
        stored.created = now() - 2 * DAY
    settings["content_retention_days"] = 1
    assert (await mesh.client.put("/admin/settings", headers=owner, json=settings)).is_success
    assert (await mesh.client.get(first_path, headers=owner)).status_code == 404
    assert (await mesh.client.get(last_path, headers=owner)).is_success

    settings["log_chat_content"] = False
    assert (await mesh.client.put("/admin/settings", headers=owner, json=settings)).is_success
    assert (await mesh.client.get(last_path, headers=owner)).status_code == 404
    async with g.db.session() as db:
        assert await db.get(RequestContent, last_path.split("/")[-2]) is None


async def test_named_model_respects_project_privacy_policy(mesh):
    owner = await mesh.login()
    _, key = await mesh.key(owner, allow_cache=True)
    await mesh.put(owner, "policies", "private-only", strategy="privacy_first", cache_ttl=300)
    await mesh.put(owner, "projects", "default", label="Default", default_policy="private-only")
    assert (
        await mesh.client.put(
            "/admin/settings", headers=owner, json={"label": "Default", "log_chat_content": True}
        )
    ).is_success

    response = await mesh.chat(key, model="mock-fast", mesh={"cache": True})
    assert (await mesh.client.get(content_path(response), headers=owner)).status_code == 404
    explanation = await mesh.inspect(owner, response)
    assert explanation["constraints"]["private"]
    assert explanation["cache"] == "bypass"
