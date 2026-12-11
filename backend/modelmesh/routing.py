import hashlib
import random
import re
from dataclasses import dataclass
from decimal import ROUND_UP, Decimal
from typing import Any

from .database import now
from .providers import compatibility
from .schema import (
    Embedding,
    Inference,
    KeySpec,
    ModelSpec,
    Policy,
    ProviderSpec,
    input_tokens,
    output_tokens,
)
from .state import State

PRESETS = {
    "cheapest": "least_cost",
    "fastest": "lowest_latency",
    "highest-quality": "quality",
    "maximum-reliability": "reliability",
    "balanced": "balanced",
    "local-first": "local_first",
    "privacy-first": "privacy_first",
    "round-robin": "round_robin",
    "weighted-round-robin": "weighted_round_robin",
    "adaptive": "adaptive",
}
MIN_UNIT = Decimal("0.000000000001")
TASK_PATTERNS = {
    "coding": r"\b(code|debug|function|python|javascript|sql|typescript)\b",
    "math": r"\b(calculate|equation|prove|algebra|solve for)\b",
    "summarization": r"\b(summarize|summarise|summary|tldr)\b",
    "translation": r"\b(translate|translation)\b",
    "extraction": r"\b(extract|identify entities)\b",
    "classification": r"\b(classify|categorize|sentiment)\b",
    "rag": r"\b(retrieved|citations|sources|using the context)\b",
    "creative": r"\b(story|poem|screenplay|creative)\b",
}


def classify(request: Inference) -> str:
    if isinstance(request, Embedding):
        return "embedding"
    if request.mesh.task:
        return request.mesh.task
    if any(
        isinstance(m.content, list) and any(p.type == "image_url" for p in m.content)
        for m in request.messages
    ):
        return "multimodal"
    if request.response_format and request.response_format.type != "text":
        return "structured"
    last = next((m.content for m in reversed(request.messages) if m.role == "user"), "")
    if isinstance(last, list):
        last = " ".join(p.text for p in last if p.type == "text")
    return next(
        (
            task
            for task, pattern in TASK_PATTERNS.items()
            if re.search(pattern, (last or "")[:4096], re.I)
        ),
        "general",
    )


def price(model: ModelSpec, prompt: int, completion: int, cached: int = 0) -> Decimal:
    cached = max(0, min(prompt, cached))
    return (
        (
            (prompt - cached) * model.input_price
            + cached
            * (model.input_price if model.cached_input_price is None else model.cached_input_price)
            + completion * model.output_price
        )
        / 1_000_000
    ).quantize(MIN_UNIT, rounding=ROUND_UP)


def provider_key(tenant: str, provider: str) -> str:
    return f"provider:{tenant}:{provider}"


def model_key(tenant: str, model: str) -> str:
    return f"model:{tenant}:{model}"


@dataclass
class Candidate:
    id: str
    model: ModelSpec
    provider: ProviderSpec
    output_tokens: int
    reserve: Decimal
    record: dict[str, Any]


@dataclass
class Decision:
    candidates: list[Candidate]
    explanation: dict[str, Any]
    policy: Policy
    tokens: int


async def decide(
    state: State,
    tenant: str,
    project: str,
    key: KeySpec,
    request: Inference,
    catalog: dict,
    policy: Policy,
    selector: str,
    budgets: list[dict],
    simulate: bool = False,
) -> Decision:
    tokens = input_tokens(request)
    task = classify(request)
    rejected = []
    candidates = []
    providers = {id: ProviderSpec.model_validate(data) for id, data in catalog["provider"].items()}
    manual = request.model != "auto" and not request.model.startswith("auto:")
    strategy = policy.strategy
    requires_private = key.private or request.mesh.private or strategy == "privacy_first"
    instant = now()
    weights = policy.weights.model_dump()
    presets = {
        "least_cost": "cost",
        "lowest_latency": "latency",
        "reliability": "reliability",
        "quality": "quality",
    }
    if strategy in presets:
        weights = {name: float(name == presets[strategy]) for name in weights}
    denominator = sum(weights.values())
    weights = {name: weight / denominator for name, weight in weights.items()}
    cost_limit = min(
        (value for value in (policy.max_cost, request.mesh.max_cost) if value is not None),
        default=None,
    )
    latency_limit = min(
        (
            value
            for value in (policy.max_latency_ms, request.mesh.max_latency_ms)
            if value is not None
        ),
        default=None,
    )
    for id, data in catalog["model"].items():
        model = ModelSpec.model_validate(data)
        provider = providers.get(model.provider)
        reasons = []
        if manual and id not in {request.model, *policy.fallback}:
            reasons.append("manual selection")
        if not model.enabled or not provider or not provider.enabled:
            reasons.append("disabled")
        if key.models and id not in key.models:
            reasons.append("key model restrictions")
        if (key.providers and model.provider not in key.providers) or (
            policy.providers and model.provider not in policy.providers
        ):
            reasons.append("provider restrictions")
        if request.mesh.provider and model.provider != request.mesh.provider:
            reasons.append("explicit provider constraint")
        if model.effective_at.timestamp() > instant:
            reasons.append("pricing not effective")
        output = output_tokens(request, model)
        if tokens + output > model.context_window or output > model.output_limit:
            reasons.append("context or output token limit")
        if not provider:
            rejected.append({"model": id, "provider": model.provider, "reasons": reasons})
            continue
        if not key.allow_mock and provider.kind == "mock":
            reasons.append("mock provider requires key permission")
        if requires_private and not provider.private:
            reasons.append("private deployment required")
        if request.mesh.deployment and request.mesh.deployment != provider.deployment:
            reasons.append("deployment restriction")
        reasons.extend(compatibility(request, provider, model))
        reserve = price(model, tokens, output)
        if (
            not model.input_price
            and not model.output_price
            and provider.kind in {"openai", "anthropic", "groq", "gemini", "openrouter"}
        ):
            reasons.append("configure positive pricing for hosted models")
        if cost_limit is not None and reserve > cost_limit:
            reasons.append("request cost limit")
        if any(b["hard"] and reserve > b["remaining"] for b in budgets):
            reasons.append("budget exhausted")
        if reasons:
            rejected.append({"model": id, "provider": model.provider, "reasons": reasons})
            continue
        live = await state.get(provider_key(tenant, model.provider)) or {}
        model_live = await state.get(model_key(tenant, id)) or {}
        if live.get("open_until", 0) > instant:
            reasons.append("provider circuit open")
        available = (
            1 - sum(exp > instant for exp in live.get("leases", {}).values()) / provider.concurrency
        )
        if available <= 0:
            reasons.append("provider concurrency saturated")
        for stats, rpm, tpm in (
            (live, provider.rpm, provider.tpm),
            (model_live, model.rpm, model.tpm),
        ):
            minute, requests, used = stats.get("rate", [0, 0, 0])
            if minute == int(instant // 60) and (
                (rpm and requests >= rpm) or (tpm and used + tokens + output > tpm)
            ):
                reasons.append("provider or model rate limit")
                break
        hist = await state.get(f"history:{tenant}:{id}:{task}") or {}
        prior = 5 / (5 + hist.get("count", 0))
        latency = model.latency_ms * prior + hist.get("latency_ms", model.latency_ms) * (1 - prior)
        reliability = model.reliability * prior + hist.get("reliability", model.reliability) * (
            1 - prior
        )
        quality_prior = model.quality.get(task, model.quality.get("general", 0.5))
        quality_count = hist.get("quality_count", 0)
        quality = (3 * quality_prior + hist.get("quality_total", 0)) / (3 + quality_count)
        if latency_limit is not None and latency > latency_limit:
            reasons.append("estimated latency exceeds limit")
        if reasons:
            rejected.append({"model": id, "provider": model.provider, "reasons": reasons})
            continue
        candidates.append(
            Candidate(
                id,
                model,
                provider,
                output,
                reserve,
                {
                    "model": id,
                    "provider": model.provider,
                    "kind": provider.kind,
                    "estimated_cost": str(reserve),
                    "latency_ms": round(latency, 3),
                    "reliability": reliability,
                    "quality": quality,
                    "quality_observations": quality_count,
                    "availability": max(0, available),
                    "observations": hist.get("count", 0),
                },
            )
        )
    max_cost = max((c.reserve for c in candidates), default=Decimal(0))
    max_latency = max((c.record["latency_ms"] for c in candidates), default=0)
    for candidate in candidates:
        data = candidate.record
        components = {
            "cost": 1 - float(candidate.reserve / max_cost) if max_cost else 1.0,
            "latency": 1 - data["latency_ms"] / max_latency if max_latency else 1.0,
            "reliability": data["reliability"],
            "quality": data["quality"],
            "availability": data["availability"],
        }
        contributions = {k: components[k] * weights[k] for k in weights}
        data.update(
            components=components, contributions=contributions, score=sum(contributions.values())
        )
    candidates.sort(key=lambda c: (-c.record["score"], c.id))
    if candidates:
        if strategy == "local_first":
            candidates.sort(key=lambda c: not c.provider.local)
        if not manual and strategy in {"round_robin", "weighted_round_robin"}:
            candidates.sort(key=lambda c: c.id)
            index = (
                0 if simulate else await state.counter(f"rotation:{tenant}:{project}:{selector}")
            )
            slots = [
                c
                for c in candidates
                for _ in range(c.model.weight if strategy == "weighted_round_robin" else 1)
            ]
            chosen = slots[index % len(slots)]
            candidates = [chosen, *(c for c in candidates if c.id != chosen.id)]
        if not manual and strategy == "adaptive" and policy.exploration:
            signature = hashlib.sha256(request.model_dump_json().encode()).hexdigest()
            context = f"{tenant}:{project}:{selector}:{task}:{tokens // 256}"
            sample = request.mesh.seed
            if sample is None:
                sample = 0 if simulate else await state.counter(f"explore:{context}")
            rng = random.Random(f"{policy.seed}:{sample}:{signature}:{tokens // 256}")
            if rng.random() < policy.exploration:
                weights_explore = [
                    (1 + c.record["observations"]) ** -0.5 * max(0.05, c.record["reliability"])
                    for c in candidates
                ]
                chosen = rng.choices(candidates, weights=weights_explore, k=1)[0]
                chosen.record["exploration"] = True
                candidates = [chosen, *(c for c in candidates if c.id != chosen.id)]
        ordered = ([request.model] if manual else [candidates[0].id]) + policy.fallback
        rank = {model: i for i, model in reversed(list(enumerate(ordered)))}
        candidates.sort(key=lambda c: rank.get(c.id, len(ordered)))
    explanation = {
        "requested_model": request.model,
        "policy": selector,
        "strategy": "manual" if manual else strategy,
        "task": task,
        "input_tokens_estimated": tokens,
        "weights": weights,
        "candidates": [c.record for c in candidates],
        "rejected": rejected,
        "selected_model": candidates[0].id if candidates else None,
        "selected_provider": candidates[0].model.provider if candidates else None,
        "selected_kind": candidates[0].provider.kind if candidates else None,
        "budgets": [
            {"id": b["id"], "remaining": str(b["remaining"]), "hard": b["hard"]} for b in budgets
        ],
        "constraints": {
            "private": requires_private,
            "max_cost": str(cost_limit) if cost_limit is not None else None,
            "max_latency_ms": latency_limit,
        },
        "attempts": [],
        "cache": "bypass",
    }
    return Decision(candidates, explanation, policy, tokens)
