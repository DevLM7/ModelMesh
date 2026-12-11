import asyncio
import json
import time
from collections.abc import Callable
from contextlib import AsyncExitStack
from typing import Any, TypeVar
from uuid import uuid4

from redis.asyncio import Redis
from redis.exceptions import WatchError

from .schema import ProviderSpec

T = TypeVar("T")
Mutation = Callable[[dict[str, Any], float], tuple[dict[str, Any], T]]


class Contention(Exception):
    pass


class State:
    def __init__(self, url: str):
        self.redis = Redis.from_url(url, decode_responses=True, socket_timeout=3) if url else None
        self.memory: dict[str, tuple[float, Any]] = {}
        self.lock = asyncio.Lock()
        self.transaction_locks = [asyncio.Lock() for _ in range(64)]
        self.operations = 0
        self.cache_expirations: dict[str, float] = {}

    async def get(self, key: str) -> Any:
        if self.redis:
            value = await self.redis.get("mm:" + key)
            return json.loads(value) if value else None
        entry = self.memory.get(key)
        return entry[1] if entry and entry[0] > time.time() else None

    async def put(self, key: str, value: Any, ttl: int) -> None:
        if self.redis:
            await self.redis.set("mm:" + key, json.dumps(value), ex=ttl)
        else:
            async with self.lock:
                self._store(key, value, ttl, time.time())

    def _store(self, key: str, value: Any, ttl: int, instant: float) -> None:
        self.memory[key] = (instant + ttl, value)
        self.operations += 1
        if self.operations % 256 == 0:
            self.memory = {name: item for name, item in self.memory.items() if item[0] > instant}

    async def put_cache(self, key: str, value: Any, ttl: int, maximum: int) -> None:
        if self.redis:
            await self.redis.execute_command(
                "EVAL",
                """
                local clock = redis.call('TIME')
                local now = tonumber(clock[1]) + tonumber(clock[2]) / 1000000
                redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', now)
                redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[2])
                redis.call('ZADD', KEYS[2], now + tonumber(ARGV[2]), KEYS[1])
                local excess = redis.call('ZCARD', KEYS[2]) - tonumber(ARGV[3])
                if excess > 0 then
                    local expired = redis.call('ZRANGE', KEYS[2], 0, excess - 1)
                    for _, key in ipairs(expired) do
                        redis.call('DEL', key)
                        redis.call('ZREM', KEYS[2], key)
                    end
                end
                """,
                2,
                "mm:" + key,
                "mm:cache-index",
                json.dumps(value),
                ttl,
                maximum,
            )
            return
        async with self.lock:
            instant = time.time()
            self.cache_expirations = {
                name: expiry for name, expiry in self.cache_expirations.items() if expiry > instant
            }
            self._store(key, value, ttl, instant)
            self.cache_expirations[key] = instant + ttl
            if len(self.cache_expirations) > maximum:
                evicted = min(self.cache_expirations, key=lambda name: self.cache_expirations[name])
                self.cache_expirations.pop(evicted)
                self.memory.pop(evicted, None)

    async def delete(self, key: str) -> None:
        if self.redis:
            await self.redis.delete("mm:" + key)
        else:
            self.memory.pop(key, None)

    async def mutate(self, keys: list[str], ttl: int, fn: Mutation[T]) -> T:
        if not self.redis:
            async with self.lock:
                instant = time.time()
                updates, result = fn({key: await self.get(key) for key in keys}, instant)
                for key, value in updates.items():
                    self._store(key, value, ttl, instant)
                return result

        names = ["mm:" + key for key in keys]
        async with AsyncExitStack() as stack:
            # Serialize overlapping keys within this process before entering the shared transaction.
            for index in sorted({hash(key) % len(self.transaction_locks) for key in keys}):
                await stack.enter_async_context(self.transaction_locks[index])
            pipe = await stack.enter_async_context(self.redis.pipeline())
            for _ in range(32):
                try:
                    await pipe.watch(*names)
                    epoch, micros = await pipe.time()
                    raw = await pipe.mget(names)
                    values = {
                        key: json.loads(value) if value else None for key, value in zip(keys, raw)
                    }
                    updates, result = fn(values, epoch + micros / 1_000_000)
                    if updates:
                        pipe.multi()
                        for key, value in updates.items():
                            pipe.set("mm:" + key, json.dumps(value), ex=ttl)
                        await pipe.execute()
                    return result
                except WatchError:
                    await asyncio.sleep(0)
        raise Contention("Could not acquire shared state")

    async def counter(self, key: str) -> int:
        return await self.mutate(
            [key], 86_400, lambda values, _: ({key: (values[key] or 0) + 1}, values[key] or 0)
        )

    async def claim(self, key: str, ttl: int) -> str | None:
        owner = uuid4().hex
        return await self.mutate(
            [key], ttl, lambda values, _: ({}, None) if values[key] else ({key: owner}, owner)
        )

    async def unclaim(self, key: str, owner: str) -> None:
        await self.mutate(
            [key], 1, lambda values, _: ({key: None}, None) if values[key] == owner else ({}, None)
        )

    async def admit(
        self,
        limits: dict[str, tuple[int, int, int]],
        tokens: int,
        lifetime: int,
        provider_key: str | None = None,
        provider: ProviderSpec | None = None,
    ) -> tuple[str | None, str | None, int]:
        permit = uuid4().hex
        keys = list(limits)

        def update(values, instant):
            minute = int(instant // 60)
            updates = {}
            for key, (rpm, tpm, concurrency) in limits.items():
                state = dict(values[key] or {})
                leases = {k: v for k, v in state.get("leases", {}).items() if v > instant}
                requests, used = (
                    state.get("rate", [minute, 0, 0])[1:]
                    if (state.get("rate", [minute])[0] == minute)
                    else (0, 0)
                )
                if (rpm and requests >= rpm) or (tpm and used + tokens > tpm):
                    return {}, (None, "rate_limit", 60 - int(instant) % 60)
                if concurrency and len(leases) >= concurrency:
                    return {}, (None, "concurrency", 1)
                if key == provider_key and provider is not None:
                    until = state.get("open_until", 0)
                    if until > instant:
                        return {}, (None, "circuit_open", max(1, int(until - instant + 1)))
                    probes = {k: v for k, v in state.get("probes", {}).items() if k in leases}
                    if until and len(probes) >= provider.half_open_probes:
                        return {}, (None, "half_open", 1)
                    if until:
                        probes[permit] = state.get("generation", 0)
                    state["probes"] = probes
                if concurrency:
                    leases[permit] = instant + lifetime
                state.update(rate=[minute, requests + 1, used + tokens], leases=leases)
                updates[key] = state
            return updates, (permit, None, 0)

        return await self.mutate(keys, max(3600, lifetime + 60), update)

    async def release(
        self,
        keys: list[str],
        permit: str,
        provider_key: str | None = None,
        provider: ProviderSpec | None = None,
        outcome: str = "neutral",
        retry_after: float = 0,
    ) -> None:
        def update(values, instant):
            updates = {}
            for key in keys:
                old = values[key]
                if not old or permit not in old.get("leases", {}):
                    continue
                state = {**old, "leases": {k: v for k, v in old["leases"].items() if k != permit}}
                if key == provider_key and provider is not None:
                    probes = dict(old.get("probes", {}))
                    probe = probes.pop(permit, None)
                    generation = old.get("generation", 0)
                    state["probes"] = probes
                    if probe == generation or not old.get("open_until"):
                        failures = [
                            t
                            for t in old.get("failures", [])
                            if t > instant - provider.failure_window
                        ]
                        if outcome == "success" and probe == generation:
                            recovered = old.get("recovered", 0) + 1
                            state["recovered"] = recovered
                            if recovered >= provider.recovery_threshold:
                                state.update(open_until=0, failures=[], recovered=0, probes={})
                        if outcome == "failure":
                            failures.append(instant)
                            state["failures"] = failures
                            if (
                                probe == generation
                                or len(failures) >= provider.failure_threshold
                                or retry_after
                            ):
                                state.update(
                                    open_until=instant + max(provider.cooldown, retry_after),
                                    recovered=0,
                                    generation=generation + 1,
                                    probes={},
                                )
                updates[key] = state
            return updates, None

        await self.mutate(keys, 3600, update)

    async def learn(
        self,
        key: str,
        latency: float,
        success: bool,
        rate_limit: bool,
        cost: float,
        ttft: float | None = None,
    ) -> None:
        def update(values, _):
            previous = values[key] or {}
            alpha = 0.15
            samples = [*previous.get("samples", [])[-127:], round(latency, 3)]
            ttft_average = previous.get("ttft_ms")
            if ttft is not None:
                ttft_average = (
                    ttft if ttft_average is None else (1 - alpha) * ttft_average + alpha * ttft
                )
            return {
                key: {
                    **previous,
                    "count": previous.get("count", 0) + 1,
                    "latency_ms": (1 - alpha) * previous.get("latency_ms", latency)
                    + alpha * latency,
                    "reliability": (1 - alpha) * previous.get("reliability", float(success))
                    + alpha * success,
                    "rate_limits": previous.get("rate_limits", 0) + rate_limit,
                    "cost": previous.get("cost", 0) + cost,
                    "p95_ms": sorted(samples)[int(0.95 * (len(samples) - 1))],
                    "ttft_ms": ttft_average,
                    "samples": samples,
                }
            }, None

        await self.mutate([key], 30 * 86400, update)

    async def feedback(self, key: str, event: str, score: float) -> None:
        def update(values, _):
            if values[event] is not None:
                return {}, None
            prior = values[key] or {}
            return {
                event: 1,
                key: {
                    **prior,
                    "quality_count": prior.get("quality_count", 0) + 1,
                    "quality_total": prior.get("quality_total", 0) + score,
                },
            }, None

        await self.mutate([key, event], 30 * 86400, update)
