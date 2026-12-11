import pytest
from conftest import MESSAGES, PASSWORD


async def test_feedback_is_explicit_idempotent_and_used_in_the_ranking(mesh):
    admin = await mesh.login()
    _, key = await mesh.key(admin)
    response = await mesh.chat(key, model="mock-fast")
    resource = "/admin/requests/" + response.headers["x-request-id"] + "/feedback"
    for _ in range(2):
        result = await mesh.client.post(resource, headers=admin, json={"score": 1})
        assert result.status_code == 200
    assert (await mesh.client.post(resource, headers=admin, json={"score": 0})).status_code == 409
    result = await mesh.client.post(
        "/admin/routing/simulate",
        headers=admin,
        json={
            "request": {"model": "auto:highest-quality", "messages": MESSAGES},
        },
    )
    assert result.is_success
    selected = result.json()["candidates"][0]
    assert selected["model"] == "mock-fast"
    assert selected["quality_observations"] == 1
    assert selected["quality"] == pytest.approx(0.625)


async def test_password_rotation_revokes_existing_sessions(mesh):
    admin = await mesh.login()
    assert (
        await mesh.client.post(
            "/admin/password",
            headers=admin,
            json={
                "current": "bad password",
                "password": "replacement-password",
            },
        )
    ).status_code == 401
    revised = await mesh.client.post(
        "/admin/password",
        headers=admin,
        json={
            "current": PASSWORD,
            "password": "replacement-password",
        },
    )
    assert revised.is_success
    assert (await mesh.client.get("/admin/session", headers=admin)).status_code == 401
    assert (
        await mesh.client.post(
            "/admin/session",
            json={
                "username": "admin",
                "password": "replacement-password",
            },
        )
    ).is_success
