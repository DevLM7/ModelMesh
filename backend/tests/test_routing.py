from modelmesh.routing import decide
from modelmesh.schema import Chat, KeySpec, ModelSpec, Policy, ProviderSpec
from modelmesh.state import State


async def test_weighted_rotation_and_adaptive_exploration_respect_eligible_models():
    state = State("")
    catalog = {
        "provider": {
            "local": ProviderSpec(kind="mock", label="Local", private=True, local=True).model_dump(
                mode="json"
            ),
            "untrusted": ProviderSpec(kind="mock", label="Other").model_dump(mode="json"),
        },
        "model": {
            "a": ModelSpec(provider="local", upstream="a", label="A", weight=2).model_dump(
                mode="json"
            ),
            "b": ModelSpec(provider="local", upstream="b", label="B", weight=1).model_dump(
                mode="json"
            ),
            "c": ModelSpec(provider="untrusted", upstream="c", label="C").model_dump(mode="json"),
        },
    }
    key = KeySpec(label="Test", allow_mock=True)
    body = {
        "model": "auto",
        "messages": [{"role": "user", "content": "debug this Python function"}],
    }
    outputs = []
    rotation = Policy(strategy="weighted_round_robin")
    for _ in range(6):
        decision = await decide(
            state,
            "tenant",
            "project",
            key,
            Chat.model_validate(
                {
                    **body,
                    "mesh": {"private": True},
                }
            ),
            catalog,
            rotation,
            "rotation",
            [],
        )
        outputs.append(decision.explanation["selected_model"])
        assert decision.explanation["task"] == "coding"
    assert outputs == ["a", "a", "b", "a", "a", "b"]
    learning = Policy(strategy="adaptive", exploration=0.25)
    results = []
    for seed in range(35):
        request = Chat.model_validate({**body, "mesh": {"private": True, "seed": seed}})
        args = (state, "tenant", "project", key, request, catalog, learning, "adaptive", [])
        decision = await decide(*args)
        replicated = await decide(*args)
        assert decision.explanation == replicated.explanation
        assert {c.id for c in decision.candidates} == {"a", "b"}
        results.extend(c.record.get("exploration", False) for c in decision.candidates)
    assert any(results)
