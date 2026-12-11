from modelmesh.benchmarks import Experiment, measurements
from modelmesh.schema import MockOptions


async def test_benchmark_seed_and_failure_recovery():
    spec = Experiment(
        policies=["fastest"],
        workload=4,
        concurrency=1,
        recovery=True,
        seed=21,
        failure=MockOptions(failure="outage", failure_rate=1),
    )
    first, second = await measurements(spec), await measurements(spec)
    for report in (first, second):
        assert report["simulated"] is True
        summary = report["results"][0]
        assert summary["successes"] == 4
        assert summary["fallbacks"] >= 1
        assert summary["circuit_before_recovery"] in {"open", "half_open"}
        assert summary["circuit_after_recovery"] == "closed"
        assert summary["recovery_ms"] > 0
        assert summary["p95_ms"] > 0 and summary["quality"] == 1
    first_raw, second_raw = [item["results"][0]["raw"] for item in (first, second)]
    assert [r["status"] for r in first_raw] == [r["status"] for r in second_raw]
