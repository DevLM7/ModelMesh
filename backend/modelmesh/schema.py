import json
import math
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

Slug = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,62}$")]
Money = Annotated[Decimal, Field(ge=0, max_digits=16, decimal_places=8)]
ProviderKind = Literal[
    "mock", "openai", "gemini", "anthropic", "groq", "openrouter", "ollama", "custom"
]
Strategy = Literal[
    "balanced",
    "least_cost",
    "lowest_latency",
    "reliability",
    "quality",
    "round_robin",
    "weighted_round_robin",
    "adaptive",
    "local_first",
    "privacy_first",
    "custom",
]
Task = Literal[
    "general",
    "coding",
    "math",
    "summarization",
    "translation",
    "extraction",
    "structured",
    "classification",
    "rag",
    "creative",
    "multimodal",
    "embedding",
]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class TextPart(Strict):
    type: Literal["text"]
    text: str


class ImageURL(Strict):
    url: str
    detail: Literal["auto", "low", "high"] | None = None

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        if not value.startswith(("https://", "data:image/")):
            raise ValueError("Image URL must use HTTPS or an image data URL")
        return value


class ImagePart(Strict):
    type: Literal["image_url"]
    image_url: ImageURL


class Function(Strict):
    name: Slug
    description: str | None = None
    parameters: dict[str, Any] | None = None
    strict: bool | None = None


class Tool(Strict):
    type: Literal["function"]
    function: Function


class FunctionCall(Strict):
    name: Slug
    arguments: str


class ToolCall(Strict):
    id: str
    type: Literal["function"]
    function: FunctionCall


class ToolChoice(Strict):
    type: Literal["function"]
    function: dict[Literal["name"], Slug]

    @model_validator(mode="after")
    def named(self):
        if "name" not in self.function:
            raise ValueError("Missing function name")
        return self


class Message(Strict):
    role: Literal["developer", "system", "user", "assistant", "tool", "function"]
    content: str | list[Annotated[TextPart | ImagePart, Field(discriminator="type")]] | None = None
    name: Slug | None = None
    tool_calls: list[ToolCall] | None = None
    function_call: FunctionCall | None = None
    tool_call_id: str | None = None

    @model_validator(mode="after")
    def validate_role(self):
        if self.content is None and not (
            self.role == "assistant" and (self.tool_calls or self.function_call)
        ):
            raise ValueError("Message content is required")
        if self.role == "tool" and not self.tool_call_id:
            raise ValueError("Tool messages require a tool call ID")
        if self.role == "function" and not self.name:
            raise ValueError("Function messages require a name")
        if self.role != "assistant" and (self.tool_calls or self.function_call):
            raise ValueError("Only assistant messages may contain calls")
        return self


class ResponseFormat(Strict):
    type: Literal["text", "json_object", "json_schema"]
    json_schema_options: dict[str, Any] | None = Field(None, alias="json_schema")

    @model_validator(mode="after")
    def validate_schema(self):
        if self.type == "json_schema" and (
            not self.json_schema_options
            or not isinstance(self.json_schema_options.get("schema"), dict)
            or not isinstance(self.json_schema_options.get("name"), str)
        ):
            raise ValueError("JSON schema response format requires a name and schema")
        return self


class MeshOptions(Strict):
    task: Task | None = None
    private: bool = False
    cache: bool = False
    semantic_cache: bool = False
    max_cost: Money | None = None
    max_latency_ms: int | None = Field(None, gt=0, le=600_000)
    deployment: Slug | None = None
    provider: Slug | None = None
    seed: int | None = None
    extensions: dict[str, Any] = Field(default_factory=dict)


class StreamOptions(Strict):
    include_usage: bool = False


class Chat(Strict):
    model: Annotated[str, StringConstraints(min_length=1, max_length=100)]
    messages: list[Message] = Field(min_length=1, max_length=256)
    stream: bool = False
    stream_options: StreamOptions | None = None
    temperature: float | None = Field(None, ge=0, le=2)
    top_p: float | None = Field(None, gt=0, le=1)
    max_tokens: int | None = Field(None, gt=0, le=262_144)
    max_completion_tokens: int | None = Field(None, gt=0, le=262_144)
    stop: str | list[str] | None = None
    response_format: ResponseFormat | None = None
    tools: list[Tool] | None = Field(None, max_length=64)
    tool_choice: Literal["none", "auto", "required"] | ToolChoice | None = None
    functions: list[Function] | None = Field(None, max_length=64)
    function_call: Literal["none", "auto"] | dict[Literal["name"], Slug] | None = None
    mesh: MeshOptions = Field(default_factory=MeshOptions)

    @model_validator(mode="after")
    def validate_generation(self):
        if self.max_tokens is not None and self.max_completion_tokens is not None:
            raise ValueError("Set one output token limit")
        if self.stream_options and not self.stream:
            raise ValueError("stream_options requires streaming")
        if (self.tools or self.tool_choice) and (self.functions or self.function_call):
            raise ValueError("Set tools or legacy functions")
        if self.tool_choice not in (None, "none") and not self.tools:
            raise ValueError("tool_choice requires tools")
        if self.function_call not in (None, "none") and not self.functions:
            raise ValueError("function_call requires functions")
        if self.stop is not None:
            stops = [self.stop] if isinstance(self.stop, str) else self.stop
            if not 1 <= len(stops) <= 4 or any(not item or len(item) > 512 for item in stops):
                raise ValueError("stop requires one to four nonempty sequences")
        return self


class Embedding(Strict):
    model: Annotated[str, StringConstraints(min_length=1, max_length=100)]
    input: str | list[str] | list[int] | list[list[int]]
    encoding_format: Literal["float", "base64"] | None = None
    dimensions: int | None = Field(None, gt=0, le=4096)
    mesh: MeshOptions = Field(default_factory=MeshOptions)

    @field_validator("input")
    @classmethod
    def validate_input(cls, value):
        if not value or (
            isinstance(value, list)
            and any(
                (isinstance(item, (str, list)) and not item)
                or (isinstance(item, int) and item < 0)
                or (isinstance(item, list) and any(token < 0 for token in item))
                for item in value
            )
        ):
            raise ValueError("Expected nonempty embedding inputs")
        return value


Inference = Chat | Embedding


class MockOptions(Strict):
    response: str = Field("ModelMesh mock response.", max_length=16000)
    latency_ms: int = Field(15, ge=0, le=60_000)
    token_delay_ms: int = Field(0, ge=0, le=5000)
    input_tokens: int | None = Field(None, ge=1, le=1_000_000)
    output_tokens: int | None = Field(None, ge=1, le=262_144)
    failure_rate: float = Field(0, ge=0, le=1)
    failure: Literal[
        "rate_limit", "timeout", "network", "upstream", "outage", "context", "safety", "interrupted"
    ] = "outage"
    failure_for_seconds: float = Field(0, ge=0, le=600)
    failure_started_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    seed: int = 42


class ProviderSpec(Strict):
    kind: ProviderKind
    label: str = Field(min_length=1, max_length=100)
    enabled: bool = True
    base_url: str | None = Field(None, max_length=1024)
    credential: str | None = Field(None, min_length=1, max_length=4096, repr=False)
    local: bool = False
    private: bool = False
    deployment: Slug = "default"
    concurrency: int = Field(32, ge=1, le=2000)
    rpm: int = Field(0, ge=0, le=10_000_000)
    tpm: int = Field(0, ge=0, le=100_000_000)
    retries: int = Field(1, ge=0, le=3)
    timeout: float = Field(25, ge=0.1, le=300)
    failure_threshold: int = Field(3, ge=1, le=100)
    failure_window: float = Field(30, gt=0, le=600)
    cooldown: float = Field(10, gt=0, le=600)
    half_open_probes: int = Field(1, ge=1, le=20)
    recovery_threshold: int = Field(1, ge=1, le=20)
    mock: MockOptions = Field(default_factory=MockOptions)

    @model_validator(mode="after")
    def validate_privacy(self):
        if (self.local or self.private) and self.kind not in {"ollama", "custom", "mock"}:
            raise ValueError("Hosted vendors cannot be marked as local or private")
        return self


class ModelSpec(Strict):
    provider: Slug
    upstream: str = Field(min_length=1, max_length=256)
    label: str = Field(min_length=1, max_length=100)
    enabled: bool = True
    chat: bool = True
    streaming: bool = False
    embeddings: bool = False
    tools: bool = False
    legacy_functions: bool = False
    structured: bool = False
    image: bool = False
    stop: bool = False
    sampling: bool = True
    context_window: int = Field(8192, ge=128, le=10_000_000)
    output_limit: int = Field(1024, ge=1, le=262_144)
    input_price: Money = Decimal(0)
    output_price: Money = Decimal(0)
    cached_input_price: Money | None = None
    pricing_version: Slug = "initial"
    effective_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    quality: dict[str, Annotated[float, Field(ge=0, le=1)]] = Field(default_factory=dict)
    latency_ms: float = Field(500, gt=0, le=600_000)
    reliability: float = Field(0.98, ge=0, le=1)
    weight: int = Field(1, ge=1, le=100)
    rpm: int = Field(0, ge=0, le=10_000_000)
    tpm: int = Field(0, ge=0, le=100_000_000)

    @model_validator(mode="after")
    def validate_limits(self):
        if self.output_limit >= self.context_window:
            raise ValueError("Output limit must be below the context window")
        if self.cached_input_price is not None and self.cached_input_price > self.input_price:
            raise ValueError("Cached input price cannot exceed input price")
        return self


class Weights(Strict):
    cost: float = Field(0.25, ge=0, le=1)
    latency: float = Field(0.25, ge=0, le=1)
    reliability: float = Field(0.25, ge=0, le=1)
    quality: float = Field(0.20, ge=0, le=1)
    availability: float = Field(0.05, ge=0, le=1)


class Policy(Strict):
    strategy: Strategy = "balanced"
    weights: Weights = Field(default_factory=Weights)
    providers: list[Slug] = Field(default_factory=list, max_length=100)
    fallback: list[Slug] = Field(default_factory=list, max_length=20)
    max_attempts: int = Field(3, ge=1, le=10)
    max_cost: Money | None = None
    max_latency_ms: int | None = Field(None, gt=0, le=600_000)
    cache_ttl: int = Field(0, ge=0, le=86_400)
    semantic_embedding_model: Slug | None = None
    semantic_threshold: float = Field(0.97, ge=0.9, le=1)
    exploration: float = Field(0.05, ge=0, le=0.25)
    seed: int = 42

    @model_validator(mode="after")
    def validate_weights(self):
        if not sum(self.weights.model_dump().values()):
            raise ValueError("At least one weight must be positive")
        return self


class KeySpec(Strict):
    label: str = Field(min_length=1, max_length=100)
    project: Slug = "default"
    expires_at: datetime | None = None
    models: list[Slug] = Field(default_factory=list, max_length=100)
    providers: list[Slug] = Field(default_factory=list, max_length=100)
    rpm: int = Field(120, ge=1, le=10_000_000)
    tpm: int = Field(100_000, ge=1, le=100_000_000)
    concurrency: int = Field(16, ge=1, le=2000)
    private: bool = False
    allow_cache: bool = False
    allow_mock: bool = False


class BudgetSpec(Strict):
    period: Literal["daily", "monthly"]
    scope: Literal["tenant", "project", "key"]
    subject: Slug | None = None
    limit: Money
    hard: bool = True
    warning: float = Field(0.8, gt=0, le=1)

    @model_validator(mode="after")
    def validate_subject(self):
        if (self.scope == "tenant") == bool(self.subject):
            raise ValueError("Project and key budgets require a subject")
        return self


class TenantSpec(Strict):
    label: str = Field(min_length=1, max_length=100)
    rpm: int = Field(3000, ge=1, le=10_000_000)
    tpm: int = Field(3_000_000, ge=1, le=100_000_000)
    concurrency: int = Field(250, ge=1, le=2000)
    retention_days: int = Field(30, ge=1, le=3650)
    log_chat_content: bool = False
    content_retention_days: int = Field(7, ge=1, le=30)


class ProjectSpec(Strict):
    label: str = Field(min_length=1, max_length=100)
    default_policy: Slug = "balanced"


class Login(Strict):
    tenant: Slug = "default"
    username: Slug
    password: str = Field(min_length=1, max_length=256, repr=False)


class MemberSpec(Strict):
    password: str = Field(min_length=12, max_length=256, repr=False)
    role: Literal["admin", "viewer"]


def token_estimate(value: Any) -> int:
    return max(1, math.ceil(len(json.dumps(value, ensure_ascii=False).encode()) / 3))


def input_tokens(request: Inference) -> int:
    if isinstance(request, Embedding):
        if isinstance(request.input, list):
            if isinstance(request.input[0], int):
                return len(request.input)
            if isinstance(request.input[0], list):
                return sum(len(item) for item in request.input if isinstance(item, list))
        return token_estimate(request.input)
    return token_estimate(request.model_dump(exclude={"mesh"}, exclude_none=True)) + 4 * len(
        request.messages
    )


def output_tokens(request: Inference, model: ModelSpec) -> int:
    if isinstance(request, Embedding):
        return 0
    return request.max_completion_tokens or request.max_tokens or min(256, model.output_limit)
