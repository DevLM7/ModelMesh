import asyncio
import base64
import hashlib
import json
import random
import struct
import time
from collections.abc import AsyncGenerator, AsyncIterator
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

from .config import Settings
from .schema import Chat, Embedding, Inference, ModelSpec, ProviderSpec, input_tokens, output_tokens

ENDPOINTS = {
    "openai": "https://api.openai.com/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
    "anthropic": "https://api.anthropic.com/v1",
    "groq": "https://api.groq.com/openai/v1",
    "openrouter": "https://openrouter.ai/api/v1",
}
FAILURES = {
    "rate_limit": (429, True),
    "timeout": (504, True),
    "network": (502, True),
    "upstream": (502, True),
    "outage": (503, True),
    "context": (400, False),
    "safety": (400, False),
    "interrupted": (502, True),
    "unsupported": (400, False),
    "upstream_auth": (502, False),
    "upstream_request": (400, False),
    "invalid_response": (502, True),
}


class ProviderError(Exception):
    def __init__(self, code: str, retry_after: float = 0, ambiguous: bool = False):
        self.code = code
        self.status, self.retryable = FAILURES[code]
        self.retry_after = retry_after
        self.ambiguous = ambiguous
        super().__init__(f"Provider returned {code.replace('_', ' ')}")


def endpoint(spec: ProviderSpec, config: Settings) -> str:
    if spec.kind == "mock":
        if spec.base_url or spec.credential:
            raise ValueError("Mock providers do not use endpoints or credentials")
        return ""
    if spec.kind in ENDPOINTS:
        fixed = ENDPOINTS[spec.kind]
        if spec.base_url and spec.base_url.rstrip("/") != fixed:
            raise ValueError("Use a custom provider for a nonstandard cloud endpoint")
        return fixed
    if not spec.base_url:
        raise ValueError("A provider endpoint is required")
    try:
        parsed = urlsplit(spec.base_url)
        normalized = httpx.URL(spec.base_url)
        origin = f"{normalized.scheme}://{normalized.netloc.decode()}"
        if (
            parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or not normalized.host
            or normalized.scheme not in {"http", "https"}
            or any(c in spec.base_url for c in ("\\", "\r", "\n", "\t", "%"))
        ):
            raise ValueError
    except (ValueError, httpx.InvalidURL) as exc:
        raise ValueError("Invalid provider endpoint") from exc
    allowed = {value.strip().rstrip("/") for value in config.allowed_origins.split(",")}
    if origin not in allowed:
        raise ValueError(
            f"Provider origin {origin} requires an explicit deployment allowlist entry"
        )
    if config.env == "production" and normalized.scheme != "https" and not spec.local:
        raise ValueError("Nonlocal production provider endpoints require HTTPS")
    return str(normalized).rstrip("/")


def compatibility(request: Inference, provider: ProviderSpec, model: ModelSpec) -> list[str]:
    reasons = []
    options = request.mesh.extensions
    if options and (
        set(options) != {provider.kind}
        or provider.kind not in {"custom", "gemini", "openrouter"}
        or not isinstance(options.get(provider.kind), dict)
        or not set(options[provider.kind]).issubset(
            {"custom": {"vendor_options"}, "gemini": {"google"}, "openrouter": {"reasoning"}}[
                provider.kind
            ]
        )
    ):
        reasons.append("provider extensions")
    if isinstance(request, Embedding):
        if not model.embeddings or provider.kind in {"anthropic", "groq"}:
            reasons.append("embeddings")
        if provider.kind in {"ollama", "gemini"} and request.encoding_format == "base64":
            reasons.append("base64 embeddings")
        if (
            provider.kind in {"ollama", "gemini"}
            and isinstance(request.input, list)
            and not (isinstance(request.input[0], str))
        ):
            reasons.append("tokenized embedding input")
        if provider.kind == "ollama" and request.dimensions:
            reasons.append("embedding dimensions")
        return reasons
    if not model.chat or (request.stream and not model.streaming):
        reasons.append("chat streaming" if request.stream else "chat")
    using_tools = bool(
        request.tools
        or request.tool_choice
        or any(msg.tool_calls or msg.role == "tool" for msg in request.messages)
    )
    if using_tools and (not model.tools or provider.kind == "mock"):
        reasons.append("tool calling")
    legacy = bool(
        request.functions
        or request.function_call
        or any(msg.function_call or msg.role == "function" for msg in request.messages)
    )
    if legacy and (not model.legacy_functions or provider.kind not in {"openai", "custom"}):
        reasons.append("legacy function calling")
    fmt = request.response_format
    if (
        fmt
        and fmt.type != "text"
        and (
            not model.structured
            or provider.kind == "anthropic"
            or (provider.kind == "mock" and fmt.type != "json_object")
        )
    ):
        reasons.append("structured output")
    if request.stop and not model.stop:
        reasons.append("stop sequences")
    if (request.temperature is not None or request.top_p is not None) and not model.sampling:
        reasons.append("sampling parameters")
    parts = [
        part
        for msg in request.messages
        for part in (msg.content if isinstance(msg.content, list) else [])
    ]
    images = [part for part in parts if part.type == "image_url"]
    if images and (not model.image or provider.kind == "mock"):
        reasons.append("image input")
    if provider.kind in {"custom", "ollama"} and any(
        not image.image_url.url.startswith("data:image/") for image in images
    ):
        reasons.append("custom and Ollama image requests require a data URL")
    if provider.kind == "anthropic":
        if request.temperature is not None and (
            request.temperature > 1 or request.top_p is not None
        ):
            reasons.append("Anthropic sampling limits")
        if any(msg.name for msg in request.messages):
            reasons.append("named messages")
        if any(part.image_url.detail is not None for part in images):
            reasons.append("image detail")
        first_dialogue = next(
            (i for i, m in enumerate(request.messages) if m.role not in {"system", "developer"}),
            len(request.messages),
        )
        if first_dialogue == len(request.messages) or any(
            m.role in {"system", "developer"} for m in request.messages[first_dialogue:]
        ):
            reasons.append("Anthropic requires system messages before dialogue")
    return reasons


def usage(prompt: int, completion: int) -> dict:
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
    }


def checked_usage(value: Any) -> dict | None:
    if not isinstance(value, dict):
        return None
    prompt, completion = value.get("prompt_tokens"), value.get("completion_tokens", 0)
    if (
        type(prompt) is not int
        or type(completion) is not int
        or not (0 <= prompt <= 2_147_483_647 and 0 <= completion <= 2_147_483_647)
    ):
        return None
    return {**value, **usage(prompt, completion)}


def completion(id: str, model: str, message: dict, finish: str, tokens: dict | None) -> dict:
    return {
        "id": "chatcmpl-" + id,
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": tokens,
    }


def chunk(id: str, model: str, delta: dict, finish: str | None = None) -> dict:
    return {
        "id": "chatcmpl-" + id,
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }


class Adapters:
    def __init__(self, client: httpx.AsyncClient, config: Settings):
        self.client = client
        self.config = config

    async def check(self, spec: ProviderSpec) -> None:
        if spec.kind == "mock":
            return
        async with self.client.stream(
            "GET",
            endpoint(spec, self.config) + "/models",
            headers=self.headers(spec),
            timeout=spec.timeout,
        ) as response:
            self.raise_status(response)

    def headers(self, provider: ProviderSpec) -> dict[str, str]:
        credential = (
            self.config.cipher().decrypt(provider.credential.encode()).decode()
            if provider.credential
            else ""
        )
        if provider.kind == "anthropic":
            return {"x-api-key": credential, "anthropic-version": "2023-06-01"}
        return {"Authorization": f"Bearer {credential}"} if credential else {}

    @staticmethod
    def raise_status(response: httpx.Response, reported_code: str = "") -> None:
        if response.is_success:
            return
        status = response.status_code
        retry_after = 0.0
        header = response.headers.get("retry-after")
        if header:
            try:
                retry_after = float(header)
            except ValueError:
                try:
                    retry_after = (
                        parsedate_to_datetime(header) - datetime.now(UTC)
                    ).total_seconds()
                except (ValueError, TypeError, OverflowError):
                    pass
        code = {
            401: "upstream_auth",
            403: "upstream_auth",
            429: "rate_limit",
            408: "timeout",
            413: "context",
            503: "outage",
            504: "timeout",
        }.get(status, "upstream" if status >= 500 else "upstream_request")
        if reported_code in {
            "content_filter",
            "safety",
            "safety_violation",
            "content_policy_violation",
        }:
            code = "safety"
        if reported_code in {"context_length_exceeded", "context_window_exceeded"}:
            code = "context"
        raise ProviderError(code, max(0, min(600, retry_after)), ambiguous=status >= 500)

    async def run(
        self,
        request: Inference,
        provider: ProviderSpec,
        model: ModelSpec,
        alias: str,
        request_id: str,
        attempt: int,
    ) -> AsyncGenerator[dict, None]:
        if provider.kind == "mock":
            async for item in self.mock(request, provider, model, alias, request_id, attempt):
                yield item
            return
        stream = isinstance(request, Chat) and request.stream
        name, body = self.payload(request, provider, model)
        try:
            async with self.client.stream(
                "POST",
                endpoint(provider, self.config) + name,
                json=body,
                headers=self.headers(provider),
                timeout=provider.timeout,
            ) as response:
                if not response.is_success:
                    reported = ""
                    if response.status_code in {400, 403, 422}:
                        try:
                            reported = (
                                (await self.read_json(response, 65_536))
                                .get("error", {})
                                .get("code", "")
                            )
                        except (ValueError, AttributeError, ProviderError):
                            pass
                    self.raise_status(response, reported if isinstance(reported, str) else "")
                if stream:
                    async for item in self.events(response, provider.kind, alias, request_id):
                        yield item
                    return
                data = await self.read_json(response)
                if provider.kind == "anthropic":
                    yield self.claude_result(data, alias, request_id)
                elif isinstance(request, Embedding):
                    if not isinstance(data.get("data"), list) or not data["data"]:
                        raise ValueError("Missing embeddings")
                    yield {**data, "object": "list", "model": alias}
                else:
                    if not isinstance(data.get("choices"), list) or not data["choices"]:
                        raise ValueError("Missing choices")
                    yield {**data, "model": alias, "object": "chat.completion"}
        except httpx.TimeoutException as exc:
            raise ProviderError(
                "timeout", ambiguous=not isinstance(exc, (httpx.ConnectTimeout, httpx.PoolTimeout))
            ) from exc
        except httpx.TransportError as exc:
            raise ProviderError(
                "network", ambiguous=not isinstance(exc, httpx.ConnectError)
            ) from exc
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise ProviderError("invalid_response", ambiguous=True) from exc

    @staticmethod
    async def read_json(response: httpx.Response, limit: int = 32_000_000) -> dict:
        data = bytearray()
        async for block in response.aiter_bytes():
            data.extend(block)
            if len(data) > limit:
                raise ValueError("Provider response too large")
        parsed = json.loads(data)
        if not isinstance(parsed, dict):
            raise ValueError("Invalid provider response")
        return parsed

    @staticmethod
    def payload(request: Inference, provider: ProviderSpec, model: ModelSpec) -> tuple[str, dict]:
        body = request.model_dump(mode="json", by_alias=True, exclude_none=True, exclude={"mesh"})
        body["model"] = model.upstream
        body.update(request.mesh.extensions.get(provider.kind, {}))
        if isinstance(request, Embedding):
            return "/embeddings", body
        maximum = output_tokens(request, model)
        body.pop("max_tokens", None)
        body.pop("max_completion_tokens", None)
        body.pop("stream_options", None)
        if provider.kind == "anthropic":
            return "/messages", Adapters.claude_payload(body, maximum)
        body["max_completion_tokens" if provider.kind in {"openai", "groq"} else "max_tokens"] = (
            maximum
        )
        if request.stream and provider.kind in {"openai", "gemini", "openrouter", "custom"}:
            body["stream_options"] = {"include_usage": True}
        return "/chat/completions", body

    @staticmethod
    def claude_payload(body: dict, maximum: int) -> dict:
        result = {k: body[k] for k in ("model", "stream", "temperature", "top_p") if k in body}
        result.update(max_tokens=maximum, messages=[])
        system = []
        for message in body["messages"]:
            role, content = message["role"], message.get("content")
            parts: list[dict[str, Any]] = (
                [{"type": "text", "text": content}] if isinstance(content, str) else (content or [])
            )
            converted = []
            for part in parts:
                if part["type"] == "text":
                    converted.append(part)
                else:
                    url = part["image_url"]["url"]
                    if url.startswith("data:"):
                        media, sep, data = url[5:].partition(";base64,")
                        if not sep or media not in {
                            "image/png",
                            "image/jpeg",
                            "image/gif",
                            "image/webp",
                        }:
                            raise ProviderError("unsupported")
                        source = {"type": "base64", "media_type": media, "data": data}
                    else:
                        source = {"type": "url", "url": url}
                    converted.append({"type": "image", "source": source})
            if role in {"system", "developer"}:
                system.extend(converted)
                continue
            if role == "tool":
                role = "user"
                converted = [
                    {
                        "type": "tool_result",
                        "tool_use_id": message["tool_call_id"],
                        "content": converted,
                    }
                ]
            for call in message.get("tool_calls", []):
                function = call["function"]
                try:
                    arguments = json.loads(function["arguments"])
                except ValueError as exc:
                    raise ProviderError("unsupported") from exc
                converted.append(
                    {
                        "type": "tool_use",
                        "id": call["id"],
                        "name": function["name"],
                        "input": arguments,
                    }
                )
            result["messages"].append({"role": role, "content": converted})
        if system:
            result["system"] = system
        if "stop" in body:
            result["stop_sequences"] = (
                [body["stop"]] if isinstance(body["stop"], str) else body["stop"]
            )
        if "tools" in body:
            result["tools"] = [
                {
                    "name": f["name"],
                    "input_schema": f.get("parameters", {"type": "object"}),
                    **{key: f[key] for key in ("description", "strict") if key in f},
                }
                for f in (item["function"] for item in body["tools"])
            ]
        choice = body.get("tool_choice")
        if choice:
            if isinstance(choice, dict):
                result["tool_choice"] = {"type": "tool", "name": choice["function"]["name"]}
            else:
                result["tool_choice"] = {"type": "any" if choice == "required" else choice}
        return result

    @staticmethod
    def finish(value: str) -> str:
        return {
            "end_turn": "stop",
            "stop_sequence": "stop",
            "max_tokens": "length",
            "tool_use": "tool_calls",
            "refusal": "content_filter",
            "pause_turn": "stop",
        }.get(value, value or "stop")

    @staticmethod
    def claude_result(data: dict, alias: str, id: str) -> dict:
        parts = data["content"]
        message: dict[str, Any] = {
            "role": "assistant",
            "content": "".join(p["text"] for p in parts if p["type"] == "text") or None,
        }
        calls = [
            {
                "id": p["id"],
                "type": "function",
                "function": {"name": p["name"], "arguments": json.dumps(p["input"])},
            }
            for p in parts
            if p["type"] == "tool_use"
        ]
        if calls:
            message["tool_calls"] = calls
        upstream = data.get("usage", {})
        prompt = sum(
            upstream.get(k, 0)
            for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
        )
        tokens = usage(prompt, upstream.get("output_tokens", 0)) if upstream else None
        if tokens and "cache_read_input_tokens" in upstream:
            tokens["prompt_tokens_details"] = {"cached_tokens": upstream["cache_read_input_tokens"]}
        return completion(id, alias, message, Adapters.finish(data["stop_reason"]), tokens)

    async def events(
        self,
        response: httpx.Response,
        kind: str,
        alias: str,
        id: str,
    ) -> AsyncIterator[dict]:
        terminal = False
        prompt = 0
        cached = 0
        data_lines: list[str] = []
        size = 0
        async for block in response.aiter_lines():
            if block.startswith("data:"):
                size += len(block)
                if size > self.config.max_body_bytes:
                    raise ValueError("Provider event too large")
                data_lines.append(block[5:].lstrip(" "))
            if block or not data_lines:
                continue
            event = "\n".join(data_lines)
            data_lines.clear()
            size = 0
            if event == "[DONE]":
                if not terminal:
                    raise ProviderError("interrupted", ambiguous=True)
                return
            data = json.loads(event)
            if data.get("error"):
                code = data["error"].get("type") or data["error"].get("code")
                raise ProviderError(
                    {
                        "overloaded_error": "outage",
                        "rate_limit_error": "rate_limit",
                        "content_filter": "safety",
                        "safety": "safety",
                    }.get(code, "upstream"),
                    ambiguous=True,
                )
            if kind != "anthropic":
                if isinstance(data.get("choices"), list):
                    terminal = terminal or any(
                        choice.get("finish_reason") is not None for choice in data["choices"]
                    )
                    yield {**data, "object": "chat.completion.chunk", "model": alias}
                continue
            event_type = data.get("type")
            if event_type == "message_stop":
                if not terminal:
                    raise ProviderError("interrupted", ambiguous=True)
                return
            if event_type == "message_start":
                tokens = data["message"].get("usage", {})
                cached = tokens.get("cache_read_input_tokens", 0)
                prompt = (
                    tokens.get("input_tokens", 0)
                    + tokens.get("cache_creation_input_tokens", 0)
                    + cached
                )
                yield chunk(id, alias, {"role": "assistant", "content": ""})
            if event_type == "content_block_start":
                part = data["content_block"]
                if part["type"] == "tool_use":
                    yield chunk(
                        id,
                        alias,
                        {
                            "tool_calls": [
                                {
                                    "index": data["index"],
                                    "id": part["id"],
                                    "type": "function",
                                    "function": {"name": part["name"], "arguments": ""},
                                }
                            ]
                        },
                    )
            if event_type == "content_block_delta":
                delta = data["delta"]
                if delta["type"] == "text_delta":
                    yield chunk(id, alias, {"content": delta["text"]})
                if delta["type"] == "input_json_delta":
                    yield chunk(
                        id,
                        alias,
                        {
                            "tool_calls": [
                                {
                                    "index": data["index"],
                                    "function": {"arguments": delta["partial_json"]},
                                }
                            ]
                        },
                    )
            if event_type == "message_delta" and data["delta"].get("stop_reason"):
                terminal = True
                tokens = usage(prompt, data.get("usage", {}).get("output_tokens", 0))
                tokens["prompt_tokens_details"] = {"cached_tokens": cached}
                yield {
                    **chunk(id, alias, {}, self.finish(data["delta"]["stop_reason"])),
                    "usage": tokens,
                }
        raise ProviderError("interrupted", ambiguous=True)

    async def mock(
        self,
        request: Inference,
        provider: ProviderSpec,
        model: ModelSpec,
        alias: str,
        id: str,
        attempt: int,
    ) -> AsyncIterator[dict]:
        mock = provider.mock
        raw = request.model_dump_json(exclude={"model", "mesh"})
        rng = random.Random(f"{mock.seed}:{request.mesh.seed}:{attempt}:{raw}")
        streaming = isinstance(request, Chat) and request.stream
        fails = (
            not mock.failure_for_seconds
            or 0 <= time.time() - mock.failure_started_at.timestamp() < mock.failure_for_seconds
        ) and rng.random() < mock.failure_rate
        await asyncio.sleep(mock.latency_ms / 1000)
        if fails and (mock.failure != "interrupted" or not streaming):
            if mock.failure == "timeout":
                await asyncio.sleep(provider.timeout)
            raise ProviderError(
                mock.failure,
                retry_after=1 if mock.failure == "rate_limit" else 0,
                ambiguous=mock.failure in {"timeout", "upstream", "outage"},
            )
        estimated_prompt = mock.input_tokens or input_tokens(request)
        if isinstance(request, Embedding):
            items: list[Any] = (
                [request.input]
                if isinstance(request.input, str) or isinstance(request.input[0], int)
                else list(request.input)
            )
            values = []
            for index, item in enumerate(items):
                digest = hashlib.sha256(json.dumps(item, ensure_ascii=False).encode()).digest()
                vector_rng = random.Random(digest)
                vector = [
                    round(vector_rng.uniform(-1, 1), 7) for _ in range(request.dimensions or 8)
                ]
                encoded = base64.b64encode(struct.pack("<" + "f" * len(vector), *vector)).decode()
                values.append(
                    {
                        "object": "embedding",
                        "index": index,
                        "embedding": encoded if request.encoding_format == "base64" else vector,
                    }
                )
            yield {
                "object": "list",
                "data": values,
                "model": alias,
                "usage": usage(estimated_prompt, 0),
            }
            return
        text = mock.response
        finish = "stop"
        stops = [request.stop] if isinstance(request.stop, str) else (request.stop or [])
        positions = [text.index(stop) for stop in stops if stop in text]
        if positions:
            text = text[: min(positions)]
        if request.response_format and request.response_format.type == "json_object":
            text = json.dumps({"text": text}, ensure_ascii=False)
        limit = output_tokens(request, model)
        words = text.split()
        if len(words) > limit:
            finish = "length"
            text = " ".join(words[:limit])
        tokens = usage(estimated_prompt, min(limit, mock.output_tokens or len(text.split())))
        if not request.stream:
            yield completion(id, alias, {"role": "assistant", "content": text}, finish, tokens)
            return
        yield chunk(id, alias, {"role": "assistant", "content": ""})
        for index in range(0, len(text), 16):
            await asyncio.sleep(mock.token_delay_ms / 1000)
            yield chunk(id, alias, {"content": text[index : index + 16]})
            if fails:
                raise ProviderError("interrupted", ambiguous=True)
        yield {**chunk(id, alias, {}, finish), "usage": tokens}
