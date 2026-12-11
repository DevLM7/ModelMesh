from collections.abc import AsyncIterator
from typing import Any

import httpx


class ModelMeshError(Exception):
    def __init__(
        self, status: int, message: str, code: str | None = None, request_id: str | None = None
    ):
        self.status, self.code, self.request_id = status, code, request_id
        super().__init__(message)


class ModelMesh:
    """Async client for inference and administrative ModelMesh endpoints."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8000",
        api_key: str = "",
        admin_token: str = "",
        timeout: float = 65,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.api_key, self.admin_token = api_key, admin_token
        self.client = httpx.AsyncClient(
            base_url=base_url.removesuffix("/").removesuffix("/v1"),
            timeout=timeout,
            transport=transport,
        )

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        await self.client.aclose()

    def headers(self, path: str) -> dict[str, str]:
        token = self.admin_token if path.startswith("/admin") else self.api_key
        return {"Authorization": f"Bearer {token}"} if token else {}

    @staticmethod
    async def check(response: httpx.Response) -> None:
        if response.is_success:
            return
        await response.aread()
        try:
            error = response.json().get("error", {})
        except (ValueError, AttributeError):
            error = {}
        raise ModelMeshError(
            response.status_code,
            error.get("message", "ModelMesh request failed"),
            error.get("code"),
            response.headers.get("x-request-id"),
        )

    async def request(self, path: str, method: str = "GET", **kwargs: Any):
        response = await self.client.request(method, path, headers=self.headers(path), **kwargs)
        await self.check(response)
        return response.json() if response.content else None

    async def chat(self, model: str, messages: list[dict], **options: Any) -> dict:
        return await self.request(
            "/v1/chat/completions",
            "POST",
            json={
                **options,
                "model": model,
                "messages": messages,
                "stream": False,
            },
        )

    async def stream(self, model: str, messages: list[dict], **options: Any) -> AsyncIterator[dict]:
        import json

        path = "/v1/chat/completions"
        async with self.client.stream(
            "POST",
            path,
            headers=self.headers(path),
            json={
                **options,
                "model": model,
                "messages": messages,
                "stream": True,
            },
        ) as response:
            await self.check(response)
            async for line in response.aiter_lines():
                if not line.startswith("data: "):
                    continue
                frame = line[6:]
                if frame == "[DONE]":
                    return
                result = json.loads(frame)
                if "error" in result:
                    error = result["error"]
                    raise ModelMeshError(
                        502, error["message"], error["code"], response.headers.get("x-request-id")
                    )
                yield result
            raise ModelMeshError(
                502,
                "Stream ended before completion",
                "interrupted",
                response.headers.get("x-request-id"),
            )

    async def embeddings(self, model: str, inputs: str | list, **options: Any) -> dict:
        return await self.request(
            "/v1/embeddings", "POST", json={**options, "model": model, "input": inputs}
        )

    async def models(self) -> dict:
        return await self.request("/v1/models")

    async def inspect(self, request_id: str) -> dict:
        from urllib.parse import quote

        return await self.request("/admin/requests/" + quote(request_id, safe=""))

    async def save_policy(self, policy_id: str, options: dict) -> dict:
        from urllib.parse import quote

        return await self.request(
            "/admin/policies/" + quote(policy_id, safe=""), "PUT", json=options
        )
