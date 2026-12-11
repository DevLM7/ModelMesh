import asyncio
import os

import pytest
from modelmesh.schema import ProviderSpec
from modelmesh.state import State


@pytest.fixture(params=["memory", "redis"])
async def coordinators(request):
    url = os.getenv("MM_TEST_REDIS_URL", "") if request.param == "redis" else ""
    if request.param == "redis" and not url:
        pytest.skip("MM_TEST_REDIS_URL is required for shared Redis integration")
    first = State(url)
    second = State(url) if url else first
    try:
        yield first, second
    finally:
        if first.redis and second.redis:
            await first.redis.aclose()
            await second.redis.aclose()


async def test_rate_limits_and_concurrency_atomic(coordinators):
    from uuid import uuid4

    first, second = coordinators
    name = uuid4().hex
    principal = {name: (5, 20, 3)}
    events = await asyncio.gather(
        *((first if i % 2 else second).admit(principal, 4, 10) for i in range(10))
    )
    granted = [permit for permit, _, _ in events if permit]
    assert len(granted) == 3
    assert {reason for _, reason, _ in events} == {None, "concurrency"}
    for permit in granted:
        await second.release([name], permit)
    assert (await first.admit(principal, 9, 10))[1] == "rate_limit"
    assert (await second.admit(principal, 4, 10))[0]
    await first.delete(name)


async def test_circuit_half_open_probes_and_recovery(coordinators):
    from uuid import uuid4

    first, second = coordinators
    name = uuid4().hex
    p = ProviderSpec(
        kind="mock",
        label="Faulty",
        failure_threshold=1,
        cooldown=0.05,
        half_open_probes=1,
        recovery_threshold=2,
    )
    limits = {name: (0, 0, 3)}
    permit, _, _ = await first.admit(limits, 10, 10, name, p)
    await second.release([name], permit, name, p, "failure")
    assert (await first.admit(limits, 10, 10, name, p))[1] == "circuit_open"
    await asyncio.sleep(0.065)
    probe, _, _ = await second.admit(limits, 10, 10, name, p)
    assert probe
    assert (await first.admit(limits, 10, 10, name, p))[1] == "half_open"
    await first.release([name], probe, name, p, "success")
    for _ in range(1):
        probe, _, _ = await second.admit(limits, 10, 10, name, p)
        await first.release([name], probe, name, p, "success")
    assert (await first.get(name))["open_until"] == 0
    await first.delete(name)


async def test_learning_tracks_recent_samples(coordinators):
    from uuid import uuid4

    first, second = coordinators
    name = uuid4().hex
    await first.learn(name, 120, True, False, 0.05, 70)
    await second.learn(name, 220, False, True, 0.03, None)
    history = await first.get(name)
    assert history["count"] == 2 and history["rate_limits"] == 1
    assert (
        history["latency_ms"] == 135 and history["reliability"] == 0.85 and history["ttft_ms"] == 70
    )
    await first.delete(name)


async def test_exact_cache_capacity_and_fill_claim(coordinators):
    from uuid import uuid4

    first, second = coordinators
    prefix = "cache:test:" + uuid4().hex
    keys = [prefix + str(index) for index in range(3)]
    for index, key in enumerate(keys):
        await first.put_cache(key, {"index": index}, 60 + index, 2)
    assert await second.get(keys[0]) is None
    assert await second.get(keys[1]) == {"index": 1}
    assert await second.get(keys[2]) == {"index": 2}
    lease = prefix + ":fill"
    winner = await first.claim(lease, 10)
    assert winner and not await second.claim(lease, 10)
    await second.unclaim(lease, "wrong-lease")
    assert not await second.claim(lease, 10)
    await first.unclaim(lease, winner)
    assert await second.claim(lease, 10)
    for key in (*keys, lease):
        await first.delete(key)
