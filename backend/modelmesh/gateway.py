import asyncio
import hashlib
import json
import math
import random
import time
from collections.abc import AsyncGenerator
from decimal import Decimal
from typing import Any
from uuid import uuid4

from anyio import CancelScope
from sqlalchemy.exc import SQLAlchemyError

from .config import Settings
from .database import Attempt, BenchmarkJob, Database, RequestLog, now
from .providers import Adapters, ProviderError, checked_usage, usage
from .routing import PRESETS, decide, model_key, price, provider_key
from .schema import Chat, Embedding, Inference, MeshOptions, Policy, input_tokens
from .security import GatewayError, InferenceKey
from .semantic import SemanticCache
from .state import State
from .telemetry import Telemetry


def benchmark_catalog_revision(catalog: dict, models: list[str]) -> str:
    entries = []
    for id in sorted(set(models)):
        model = catalog["model"].get(id)
        provider = catalog["provider"].get(model["provider"]) if model else None
        entries.append((id, model, provider))
    return hashlib.sha256(json.dumps(entries, sort_keys=True).encode()).hexdigest()


class Gateway:
    def __init__(
        self,
        database: Database,
        state: State,
        adapters: Adapters,
        config: Settings,
        metrics: Telemetry,
        semantic: SemanticCache | None = None,
    ):
        self.db, self.state, self.adapters, self.config, self.metrics = (
            database,
            state,
            adapters,
            config,
            metrics,
        )
        self.semantic = semantic

    async def route(
        self,
        key: InferenceKey,
        request: Inference,
        simulate: bool = False,
        override: Policy | None = None,
    ):
        catalog = await self.db.catalog(key.tenant, "model", "provider", "policy", "project")
        project = catalog["project"].get(key.spec.project)
        if not project:
            raise GatewayError(403, "invalid_project", "Project is unavailable")
        selector = (
            request.model.removeprefix("auto:")
            if request.model.startswith("auto:")
            else project["default_policy"]
        )
        policy_data = catalog["policy"].get(selector)
        if not override and not policy_data and selector not in PRESETS:
            raise GatewayError(404, "policy_not_found", "Routing policy was not found")
        if (
            not request.model.startswith("auto:")
            and request.model != "auto"
            and request.model not in catalog["model"]
        ):
            raise GatewayError(404, "model_not_found", "Model was not found")
        policy = override or Policy.model_validate(
            policy_data or {"strategy": PRESETS.get(selector, "balanced")}
        )
        async with self.db.session() as db:
            budgets = await self.db.balances(db, key.tenant, key.spec.project, key.id)
        decision = await decide(
            self.state,
            key.tenant,
            key.spec.project,
            key.spec,
            request,
            catalog,
            policy,
            selector,
            budgets,
            simulate,
        )
        revision = hashlib.sha256(
            json.dumps(
                {kind: catalog[kind] for kind in ("provider", "model", "policy", "project")},
                sort_keys=True,
            ).encode()
        ).hexdigest()
        return decision, revision, catalog

    async def run(
        self,
        key: InferenceKey,
        request: Inference,
        id: str,
        *,
        benchmark: BenchmarkJob | None = None,
    ) -> AsyncGenerator[dict, None]:
        started = time.perf_counter()
        deadline = asyncio.get_running_loop().time() + self.config.deadline_seconds
        status = "cancelled"
        detail: dict[str, Any] = {
            "requested_model": request.model,
            "attempts": [],
            "cache": "bypass",
        }
        scope = f"{key.tenant}:{key.spec.project}"
        permit = None
        cache_claim: tuple[str, str] | None = None
        requests = {
            f"tenant:{key.tenant}": (
                key.tenant_spec.rpm,
                key.tenant_spec.tpm,
                key.tenant_spec.concurrency,
            ),
            f"key:{key.id}": (key.spec.rpm, key.spec.tpm, key.spec.concurrency),
        }
        lifetime = math.ceil(self.config.deadline_seconds) + 10
        await self.db.start_request(
            RequestLog(
                id=id,
                tenant=key.tenant,
                project=key.spec.project,
                key=key.id,
                created=now(),
                status="active",
                data={"requested_model": request.model},
            )
        )
        self.metrics.inflight.inc()
        try:
            tokens = input_tokens(request)
            if isinstance(request, Chat):
                tokens += request.max_completion_tokens or request.max_tokens or 256
            with self.metrics.span("rate_limit"):
                permit, reason, retry = await self.state.admit(requests, tokens, lifetime)
            if not permit:
                raise GatewayError(429, reason or "rate_limit", "Request capacity exceeded", retry)
            with self.metrics.span("routing"):
                override = (
                    Policy.model_validate(
                        {"strategy": PRESETS[request.model.removeprefix("auto:")]}
                    )
                    if benchmark
                    else None
                )
                decision, revision, catalog = await self.route(key, request, override=override)
            if benchmark and (
                not benchmark.lease_owner
                or benchmark.catalog_revision
                != benchmark_catalog_revision(catalog, key.spec.models)
            ):
                raise GatewayError(
                    409, "experiment_catalog_changed", "Live benchmark catalog changed"
                )
            detail = decision.explanation
            detail["authentication"] = "benchmark" if benchmark else "api_key"
            if benchmark:
                detail["experiment_id"] = benchmark.id
            stream = isinstance(request, Chat) and request.stream
            if not decision.candidates:
                reasons = [reason for item in detail["rejected"] for reason in item["reasons"]]
                if "budget exhausted" in reasons:
                    raise GatewayError(429, "budget_exhausted", "Budget cannot cover this request")
                if any(
                    r in reasons
                    for r in (
                        "provider circuit open",
                        "provider concurrency saturated",
                        "provider or model rate limit",
                    )
                ):
                    raise GatewayError(503, "no_capacity", "No eligible provider has capacity", 1)
                raise GatewayError(
                    400, "no_eligible_model", "No model meets the request constraints"
                )
            cache_key = None
            semantic_namespace = None
            semantic_vector = None
            first = decision.candidates[0].id
            cache_safe = not isinstance(request, Chat) or (
                not request.stream
                and not request.tools
                and not request.functions
                and not request.tool_choice
                and not request.function_call
                and all(
                    m.role not in {"tool", "function"} and not (m.tool_calls or m.function_call)
                    for m in request.messages
                )
            )
            if (
                decision.policy.cache_ttl
                and request.mesh.cache
                and key.spec.allow_cache
                and not request.mesh.private
                and not key.spec.private
                and cache_safe
            ):
                version = await self.state.get(f"cache-version:{scope}")
                digest = self.config.digest(
                    "cache",
                    json.dumps(
                        [request.model_dump(mode="json"), revision, first, version], sort_keys=True
                    ),
                )
                cache_key = f"cache:{scope}:{digest}"
                with self.metrics.span("cache_lookup"):
                    cached = await self.state.get(cache_key)
                    if not cached:
                        lock = f"fill:{cache_key}"
                        owner = await self.state.claim(lock, lifetime)
                        if owner:
                            cache_claim = (lock, owner)
                            cached = await self.state.get(cache_key)
                        else:
                            # A short wait absorbs bursts while keeping provider latency bounded.
                            for _ in range(8):
                                if asyncio.get_running_loop().time() + 0.025 >= deadline:
                                    break
                                await asyncio.sleep(0.025)
                                cached = await self.state.get(cache_key)
                                if cached:
                                    detail["cache_coalesced"] = True
                                    break
                detail["cache"] = "hit" if cached else "miss"
                self.metrics.cache.labels(detail["cache"]).inc()
                if cached:
                    document = cached["response"]
                    if "id" in document:
                        document = {**document, "id": "chatcmpl-" + id}
                    detail["cost_avoided"] = cached["amount"]
                    status = "success"
                    yield document
                    return
                embedding_model = decision.policy.semantic_embedding_model
                semantic_input = (
                    request.messages[0].content
                    if isinstance(request, Chat)
                    and len(request.messages) == 1
                    and request.messages[0].role == "user"
                    and isinstance(request.messages[0].content, str)
                    and request.mesh.task == "creative"
                    and request.response_format is None
                    and not request.mesh.extensions
                    else None
                )
                if request.mesh.semantic_cache:
                    detail["semantic_cache"] = "bypass"
                if (
                    self.semantic
                    and request.mesh.semantic_cache
                    and embedding_model
                    and semantic_input
                ):
                    configuration = request.model_dump(mode="json", exclude={"messages"})
                    semantic_namespace = self.config.digest(
                        "semantic",
                        json.dumps(
                            [
                                configuration,
                                revision,
                                first,
                                version,
                                key.spec.project,
                                embedding_model,
                            ],
                            sort_keys=True,
                        ),
                    )
                    embedding_id = uuid4().hex
                    detail["embedding_request_id"] = embedding_id
                    iterator = self.run(
                        key,
                        Embedding(
                            model=embedding_model,
                            input=semantic_input,
                            encoding_format="float",
                            mesh=MeshOptions(max_cost=Decimal(0), private=True),
                        ),
                        embedding_id,
                    )
                    try:
                        async with asyncio.timeout_at(deadline):
                            encoded = await anext(iterator)
                            await anext(iterator, None)
                        if encoded.get("model") == embedding_model:
                            vector = encoded["data"][0]["embedding"]
                            cached = await self.semantic.lookup(
                                key.tenant,
                                semantic_namespace,
                                vector,
                                decision.policy.semantic_threshold,
                            )
                            semantic_vector = vector
                            detail["semantic_cache"] = "hit" if cached else "miss"
                            self.metrics.cache.labels("semantic_" + detail["semantic_cache"]).inc()
                            if cached:
                                detail["cache"] = "semantic_hit"
                                detail["cache_similarity"] = cached["similarity"]
                                detail["cost_avoided"] = cached["amount"]
                                status = "success"
                                yield {**cached["response"], "id": "chatcmpl-" + id}
                                return
                    except (
                        GatewayError,
                        SQLAlchemyError,
                        TimeoutError,
                        ValueError,
                        KeyError,
                        IndexError,
                        TypeError,
                    ):
                        detail["semantic_cache"] = "unavailable"
                    finally:
                        with CancelScope(shield=True):
                            await iterator.aclose()
            last_error: GatewayError | None = None
            spent = Decimal(0)
            attempt_count = 0
            for candidate in decision.candidates:
                pkey = provider_key(key.tenant, candidate.model.provider)
                mkey = model_key(key.tenant, candidate.id)
                provider = candidate.provider
                limits = {
                    pkey: (provider.rpm, provider.tpm, provider.concurrency),
                    mkey: (candidate.model.rpm, candidate.model.tpm, 0),
                }
                for index in range(provider.retries + 1):
                    if (
                        attempt_count >= decision.policy.max_attempts
                        or asyncio.get_running_loop().time() >= deadline
                    ):
                        break
                    max_cost = detail["constraints"]["max_cost"]
                    if max_cost is not None and spent + candidate.reserve > Decimal(max_cost):
                        last_error = GatewayError(
                            429, "cost_limit", "Attempt would exceed the request cost limit"
                        )
                        break
                    slot, reason, retry = await self.state.admit(
                        limits, decision.tokens + candidate.output_tokens, lifetime, pkey, provider
                    )
                    if not slot:
                        detail["attempts"].append(
                            {
                                "model": candidate.id,
                                "status": reason,
                                "provider": candidate.model.provider,
                            }
                        )
                        last_error = GatewayError(
                            503, "no_capacity", "No eligible provider has capacity", retry
                        )
                        break
                    ticket = Attempt(
                        id=uuid4().hex,
                        request=id,
                        tenant=key.tenant,
                        project=key.spec.project,
                        key=key.id,
                        model=candidate.id,
                        provider=candidate.model.provider,
                        amount=(
                            price(
                                candidate.model,
                                candidate.model.context_window,
                                candidate.output_tokens,
                            )
                            if benchmark
                            else candidate.reserve
                        ),
                        created=now(),
                        status="reserved",
                        data={
                            "pricing_version": candidate.model.pricing_version,
                            "mock": provider.kind == "mock",
                            "effective_at": candidate.model.effective_at.isoformat(),
                            "input_price": str(candidate.model.input_price),
                            "output_price": str(candidate.model.output_price),
                            "cached_input_price": str(candidate.model.cached_input_price)
                            if candidate.model.cached_input_price is not None
                            else None,
                        },
                    )
                    try:
                        with self.metrics.span("budget_reservation"):
                            provider_id = candidate.model.provider
                            policy_id = detail["policy"]
                            rejected = await self.db.reserve(
                                ticket,
                                {
                                    ("provider", provider_id): catalog["provider"][provider_id],
                                    ("model", candidate.id): catalog["model"][candidate.id],
                                    ("policy", policy_id): catalog["policy"].get(policy_id),
                                    ("project", key.spec.project): catalog["project"][
                                        key.spec.project
                                    ],
                                },
                                benchmark_lease=benchmark.lease_owner if benchmark else None,
                            )
                    except BaseException:
                        with CancelScope(shield=True):
                            try:
                                await self.db.settle(
                                    ticket, "released", Decimal(0), {"status": "not_dispatched"}
                                )
                            finally:
                                await self.state.release(list(limits), slot, pkey, provider)
                        raise
                    if rejected:
                        await self.state.release(list(limits), slot, pkey, provider)
                        detail["attempts"].append(
                            {
                                "model": candidate.id,
                                "status": "reservation_rejected",
                                "provider": candidate.model.provider,
                            }
                        )
                        if rejected == "routing_changed":
                            raise GatewayError(
                                409, rejected, "Routing configuration changed during inference"
                            )
                        if rejected == "invalid_key":
                            raise GatewayError(
                                401, rejected, "Inference API key is invalid or expired"
                            )
                        if rejected == "experiment_lease_lost":
                            raise GatewayError(409, rejected, "Benchmark worker lease expired")
                        last_error = GatewayError(
                            429, rejected, "Budget no longer permits this attempt"
                        )
                        break
                    attempt_count += 1
                    begin_attempt = time.perf_counter()
                    sent = False
                    finish = "cancelled"
                    failure: ProviderError | None = None
                    token_data = None
                    ttft = None
                    result: dict = {}
                    iterator = self.adapters.run(
                        request, provider, candidate.model, candidate.id, id, attempt_count
                    )
                    detail.update(
                        selected_model=candidate.id,
                        selected_provider=candidate.model.provider,
                        selected_kind=provider.kind,
                    )
                    try:
                        while True:
                            try:
                                attempt_deadline = min(
                                    deadline,
                                    asyncio.get_running_loop().time()
                                    + max(
                                        0, provider.timeout - (time.perf_counter() - begin_attempt)
                                    ),
                                )
                                with self.metrics.span("provider_invocation"):
                                    async with asyncio.timeout_at(attempt_deadline):
                                        result = await anext(iterator)
                            except StopAsyncIteration:
                                break
                            token_data = checked_usage(result.get("usage")) or token_data
                            if stream:
                                visible = any(
                                    any(
                                        choice.get("delta", {}).get(name)
                                        for name in ("content", "tool_calls", "function_call")
                                    )
                                    for choice in result.get("choices", [])
                                )
                                if visible and ttft is None:
                                    ttft = (time.perf_counter() - started) * 1000
                                    self.metrics.ttft.observe(ttft / 1000)
                                    detail["ttft_ms"] = round(ttft, 3)
                                if result.get("choices"):
                                    sent = True
                                    yield {k: v for k, v in result.items() if k != "usage"}
                        finish = "success"
                    except TimeoutError:
                        failure = ProviderError("timeout", ambiguous=True)
                        finish = failure.code
                    except ProviderError as exc:
                        failure = exc
                        finish = exc.code
                    finally:
                        with CancelScope(shield=True):
                            await iterator.aclose()
                            duration = (time.perf_counter() - begin_attempt) * 1000
                            source = "estimated"
                            amount = ticket.amount
                            if token_data:
                                source = "actual"
                                cached_usage = (token_data.get("prompt_tokens_details") or {}).get(
                                    "cached_tokens", 0
                                )
                                if not isinstance(cached_usage, int):
                                    cached_usage = 0
                                amount = price(
                                    candidate.model,
                                    token_data["prompt_tokens"],
                                    token_data["completion_tokens"],
                                    cached_usage,
                                )
                            elif failure and not failure.ambiguous:
                                source, amount = "released", Decimal(0)
                            elif finish == "success":
                                token_data = usage(decision.tokens, candidate.output_tokens)
                            if provider.kind == "mock" and source == "actual":
                                source = "estimated"
                            outcome = (
                                "success"
                                if finish == "success"
                                else ("failure" if failure and failure.retryable else "neutral")
                            )
                            record = {
                                "id": ticket.id,
                                "model": candidate.id,
                                "provider": candidate.model.provider,
                                "status": finish,
                                "latency_ms": round(duration, 3),
                                "cost": str(amount),
                                "cost_source": source,
                                "usage": token_data,
                                "attempt": index + 1,
                                "output_started": sent,
                                "ambiguous": bool(failure and failure.ambiguous),
                            }
                            detail["attempts"].append(record)
                            spent += amount
                            with self.metrics.span("usage_accounting"):
                                await self.db.settle(ticket, source, amount, record)
                            await self.state.release(
                                list(limits),
                                slot,
                                pkey,
                                provider,
                                outcome,
                                failure.retry_after if failure else 0,
                            )
                            self.metrics.attempt.labels(provider.kind, finish).inc()
                            self.metrics.upstream.labels(provider.kind).observe(duration / 1000)
                            self.metrics.cost.labels(source).inc(float(amount))
                            if token_data:
                                for direction in ("prompt", "completion"):
                                    self.metrics.tokens.labels(direction, source).inc(
                                        token_data[direction + "_tokens"]
                                    )
                            if outcome != "neutral":
                                for history in (
                                    f"history:{key.tenant}:{candidate.id}:{detail['task']}",
                                    f"provider-history:{key.tenant}:{candidate.model.provider}",
                                ):
                                    await self.state.learn(
                                        history,
                                        duration,
                                        outcome == "success",
                                        finish == "rate_limit",
                                        float(amount),
                                        ttft,
                                    )
                    if not failure:
                        status = "success"
                        if (
                            stream
                            and isinstance(request, Chat)
                            and request.stream_options
                            and request.stream_options.include_usage
                        ):
                            yield {
                                "id": result.get("id", "chatcmpl-" + id),
                                "created": result.get("created", int(now())),
                                "object": "chat.completion.chunk",
                                "model": candidate.id,
                                "choices": [],
                                "usage": token_data,
                            }
                        if not stream:
                            result["usage"] = token_data
                            refused = any(
                                item.get("finish_reason") == "content_filter"
                                or (item.get("message") or {}).get("refusal")
                                for item in result.get("choices", [])
                            )
                            if (
                                cache_key
                                and candidate.id == first
                                and not refused
                                and len(json.dumps(result)) <= 262_144
                            ):
                                await self.state.put_cache(
                                    cache_key,
                                    {"response": result, "amount": str(amount)},
                                    decision.policy.cache_ttl,
                                    self.config.cache_entries,
                                )
                                if self.semantic and semantic_namespace and semantic_vector:
                                    try:
                                        await self.semantic.store(
                                            cache_key,
                                            key.tenant,
                                            semantic_namespace,
                                            semantic_vector,
                                            decision.policy.cache_ttl,
                                            {"response": result, "amount": str(amount)},
                                        )
                                    except SQLAlchemyError:
                                        detail["semantic_cache"] = "store_unavailable"
                            yield result
                        return
                    last_error = GatewayError(
                        failure.status, failure.code, str(failure), math.ceil(failure.retry_after)
                    )
                    if sent or not failure.retryable:
                        raise last_error
                    # A timeout or interrupted connection may already be billable. Record it and
                    # prefer the next candidate instead of retrying the same upstream.
                    if failure.ambiguous or failure.retry_after or index >= provider.retries:
                        break
                    delay = (0.03 * 2**index) * random.uniform(0.5, 1.5)
                    if asyncio.get_running_loop().time() + delay >= deadline:
                        break
                    await asyncio.sleep(delay)
            raise last_error or GatewayError(
                504, "deadline", "Request deadline or attempt limit reached"
            )
        except GatewayError as exc:
            status = exc.code
            raise
        except asyncio.CancelledError:
            raise
        except GeneratorExit:
            raise
        except Exception:
            status = "internal_error"
            raise
        finally:
            with CancelScope(shield=True):
                if cache_claim:
                    await self.state.unclaim(*cache_claim)
                if permit:
                    await self.state.release(list(requests), permit)
                latency = (time.perf_counter() - started) * 1000
                detail["status"] = status
                detail["total_cost"] = str(
                    sum((Decimal(a.get("cost", "0")) for a in detail["attempts"]), Decimal(0))
                )
                detail["latency_ms"] = round(latency, 3)
                await self.db.finish_request(id, status, latency, detail)
                self.metrics.inflight.dec()
                self.metrics.requests.labels(status).inc()
                self.metrics.latency.observe(latency / 1000)
                self.metrics.log(id, status, round(latency, 3))
