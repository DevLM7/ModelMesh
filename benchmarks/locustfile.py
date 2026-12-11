import os

from locust import HttpUser, between, task


class GatewayUser(HttpUser):
    wait_time = between(0, 0.05)

    def on_start(self):
        self.client.headers["Authorization"] = "Bearer " + os.environ["MM_API_KEY"]

    @task(4)
    def chat(self):
        self.client.post(
            "/v1/chat/completions",
            json={
                "model": os.getenv("MM_LOAD_MODEL", "mock-fast"),
                "messages": [{"role": "user", "content": "Run a deterministic mock completion."}],
                "max_tokens": 64,
            },
        )

    @task(1)
    def embeddings(self):
        self.client.post(
            "/v1/embeddings", json={"model": "mock-fast", "input": "offline benchmark"}
        )
