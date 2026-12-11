import json

import httpx
import pytest
from modelmesh.config import Settings
from modelmesh.providers import Adapters, ProviderError, compatibility, endpoint
from modelmesh.schema import Chat, Embedding, ModelSpec, ProviderSpec

SETTINGS = Settings(
    env="test",
    secret="temporary-adapter-test-secret-1234",
    admin_password="disposable-test-password",
    allowed_origins="http://ollama.test:11434,https://custom.test",
)
MODEL = ModelSpec(
    provider="p",
    upstream="vendor/model",
    label="Contract",
    image=True,
    tools=True,
    legacy_functions=True,
    structured=True,
    chat=True,
    streaming=True,
    embeddings=True,
)


@pytest.mark.parametrize(
    ("kind", "url"),
    [
        ("openai", "https://api.openai.com/v1"),
        ("gemini", "https://generativelanguage.googleapis.com/v1beta/openai"),
        ("groq", "https://api.groq.com/openai/v1"),
        ("openrouter", "https://openrouter.ai/api/v1"),
        ("ollama", "http://ollama.test:11434/v1"),
        ("custom", "https://custom.test/v1"),
    ],
)
async def test_openai_family_chat_and_stream_contract(kind, url):
    secret = SETTINGS.cipher().encrypt(b"contract-only-token").decode()
    provider = ProviderSpec(kind=kind, label="Provider", base_url=url, credential=secret)

    def response(request):
        assert str(request.url) == url + "/chat/completions"
        assert request.headers["authorization"] == "Bearer contract-only-token"
        data = json.loads(request.content)
        assert data["model"] == "vendor/model"
        limit = "max_completion_tokens" if kind in {"openai", "groq"} else "max_tokens"
        assert data[limit] == 128
        assert data["messages"] == [{"role": "user", "content": "test"}]
        if data["stream"]:
            return httpx.Response(
                200,
                text=(
                    'data: {"id":"1","created":1,"choices":[{"index":0,"delta":{"content":"hello"},"finish_reason":null}]}\n\n'
                    'data: {"id":"1","created":1,"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
                    "data: [DONE]\n\n"
                ),
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"role": "assistant", "content": "hello"}, "finish_reason": "stop"}
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        adapters = Adapters(client, SETTINGS)
        for stream in (False, True):
            chat = Chat.model_validate(
                {
                    "model": "alias",
                    "messages": [{"role": "user", "content": "test"}],
                    "max_tokens": 128,
                    "stream": stream,
                }
            )
            assert compatibility(chat, provider, MODEL) == []
            result = [
                frame async for frame in adapters.run(chat, provider, MODEL, "alias", "req", 1)
            ]
            assert result[0]["model"] == "alias"
            if stream:
                assert result[-1]["choices"][0]["finish_reason"] == "stop"
            else:
                assert result[0]["choices"][0]["message"]["content"] == "hello"


async def test_anthropic_native_messages_and_stream_contract():
    provider = ProviderSpec(
        kind="anthropic", label="Anthropic", credential=SETTINGS.cipher().encrypt(b"abc").decode()
    )

    def response(request):
        assert str(request.url) == "https://api.anthropic.com/v1/messages"
        assert request.headers["x-api-key"] == "abc"
        body = json.loads(request.content)
        assert body["system"] == [{"type": "text", "text": "system"}]
        assert body["max_tokens"] == 40
        assert body["tools"][0]["input_schema"]["type"] == "object"
        if body["stream"]:
            packets = [
                {
                    "type": "message_start",
                    "message": {"usage": {"input_tokens": 10, "cache_read_input_tokens": 3}},
                },
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "tool_use", "id": "tc", "name": "lookup"},
                },
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "input_json_delta", "partial_json": "{}"},
                },
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "tool_use"},
                    "usage": {"output_tokens": 5},
                },
                {"type": "message_stop"},
            ]
            return httpx.Response(
                200, text="".join("data: " + json.dumps(packet) + "\n\n" for packet in packets)
            )
        return httpx.Response(
            200,
            json={
                "content": [{"type": "tool_use", "id": "tc", "name": "lookup", "input": {}}],
                "stop_reason": "tool_use",
                "usage": {"input_tokens": 10, "cache_read_input_tokens": 3, "output_tokens": 5},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        adapters = Adapters(client, SETTINGS)
        for stream in (False, True):
            request = Chat.model_validate(
                {
                    "model": "alias",
                    "messages": [
                        {"role": "system", "content": "system"},
                        {"role": "user", "content": "test"},
                    ],
                    "stream": stream,
                    "max_tokens": 40,
                    "tools": [{"type": "function", "function": {"name": "lookup"}}],
                }
            )
            items = [
                item async for item in adapters.run(request, provider, MODEL, "alias", "req", 1)
            ]
            assert items[-1]["choices"][0]["finish_reason"] == "tool_calls"
            assert items[-1]["usage"]["total_tokens"] == 18
            assert items[-1]["usage"]["prompt_tokens_details"]["cached_tokens"] == 3
    assert compatibility(Embedding(model="alias", input="x"), provider, MODEL) == ["embeddings"]


@pytest.mark.parametrize(
    ("status", "code", "ambiguous"),
    [
        (400, "context", False),
        (403, "safety", False),
        (429, "rate_limit", False),
        (503, "outage", True),
    ],
)
async def test_provider_errors_are_normalized_and_redacted(status, code, ambiguous):
    adapter = ProviderSpec(kind="openai", label="OpenAI")
    chat = Chat.model_validate(
        {"model": "alias", "messages": [{"role": "user", "content": "test"}]}
    )
    raw_code = "context_length_exceeded" if status == 400 else "content_filter"
    if status >= 429:
        raw_code = "not_used"
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                status,
                json={"error": {"code": raw_code, "message": "sensitive upstream body"}},
                headers={"retry-after": "2"},
            )
        )
    ) as client:
        with pytest.raises(ProviderError) as raised:
            await anext(Adapters(client, SETTINGS).run(chat, adapter, MODEL, "alias", "req", 1))
        assert raised.value.code == code and raised.value.ambiguous == ambiguous
        assert "sensitive" not in str(raised.value)
        if status == 429:
            assert raised.value.retry_after == 2


@pytest.mark.parametrize(
    "origin",
    [
        "http://169.254.169.254/latest",
        "https://custom.test@127.0.0.1",
        "http://custom.test/v1",
        "https://custom.test:444/v1",
        "https://custom.test/v1?forward=http://127.0.0.1",
    ],
)
def test_allowlist_requires_exact_approved_origin(origin):
    with pytest.raises(ValueError):
        endpoint(ProviderSpec(kind="custom", label="Egress", base_url=origin), SETTINGS)
