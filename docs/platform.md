# ModelMesh architecture and operations

## Deployment

```mermaid
flowchart LR
    Client[OpenAI SDK or CLI] --> Gateway[FastAPI gateway replicas]
    Console[Next.js console] --> Gateway
    Gateway --> Database[(PostgreSQL)]
    Gateway --> Redis[(Redis)]
    Gateway --> Adapters[Provider adapters]
    Adapters --> Hosted[Cloud inference APIs]
    Adapters --> Local[Ollama and custom endpoints]
    Adapters --> Mock[Deterministic mock provider]
    Prometheus --> Gateway
    Gateway --> Collector[Optional OTLP receiver]
    Prometheus --> Grafana
```

The modular monolith shares configuration and accounting in PostgreSQL. Redis coordinates admission, rolling history, cache entries and administrative sessions. Replicas must share `MM_SECRET`, the database and the coordination store. The local mode combines SQLite with an in-memory coordinator for offline development and tests.

| Setting | Purpose |
| --- | --- |
| `MM_SECRET` | Stable secret of at least 32 characters for key digests, provider encryption and cache identities |
| `MM_ADMIN_USER`, `MM_ADMIN_PASSWORD` | Initial workspace owner. The password requires 12–256 characters |
| `MM_ENV` | `development`, `test`, or `production`. Production requires PostgreSQL, Redis, a metrics token and demo mode disabled |
| `MM_DEMO` | Seeds two mock providers at first bootstrap |
| `MM_DATABASE_URL`, `MM_REDIS_URL` | SQLAlchemy and Redis connection strings. Compose configures them from service names |
| `MM_DB_PASSWORD` | URL-safe PostgreSQL password used by Compose |
| `MM_ALLOWED_ORIGINS` | Comma-separated exact HTTP(S) origins for custom and Ollama providers |
| `MM_CORS_ORIGINS` | Explicit cross-origin browser clients. The dashboard is same-origin by default |
| `MM_MAX_BODY_BYTES`, `MM_DEADLINE_SECONDS` | Request input cap and provider orchestration deadline |
| `MM_METRICS_TOKEN` | Bearer credential for /metrics. Anonymous metrics are available in development if unset |
| `MM_TRACE_ENDPOINT` | Full HTTP OTLP traces endpoint |
| `MM_SEMANTIC_CACHE` | Optional PostgreSQL pgvector cache, off by default |
| `MM_CACHE_ENTRIES` | Maximum exact-cache entries per Redis instance or offline process, default 256 |
| `MM_BACKEND_URL` | Server-side Next.js gateway origin |

Run migrations once per deployment before starting replicas. The Compose migration service handles this ordering. Use managed backups for PostgreSQL and persistent Redis state. Put TLS, capacity limits and production egress restrictions at the ingress and network layers. Bind trusted custom origins narrowly, including their ports. Protect host DNS and the configured downstream services. Exclude inference bodies from proxy access logs.

The optional `observability` Compose profile adds Prometheus and Grafana. Its scrape file targets the local development gateway. Configure Prometheus authentication separately when metrics are protected. An external OpenTelemetry collector can receive spans via `MM_TRACE_ENDPOINT`.

## Request lifecycle

```mermaid
flowchart TD
    Request --> Validate[Bound and validate input]
    Validate --> Authenticate[Verify scoped inference key]
    Authenticate --> Rate[Acquire tenant and key admission]
    Rate --> Route[Filter and rank candidates]
    Route --> Cache{Opt-in cache hit}
    Cache -->|Yes| Reply
    Cache -->|Miss| Admit[Acquire provider and model admission]
    Admit --> Reserve[Reserve estimated cost]
    Reserve --> Invoke[Execute provider request]
    Invoke --> Reconcile[Record usage and update health]
    Reconcile -->|Retryable before output| Admit
    Reconcile --> Reply[Finish response and record explanation]
```

The request explorer stores configuration selectors, cache outcome, ranked candidates, rejection reasons, attempt statuses, timing and token counts. Request and attempt identifiers correlate records. Prometheus labels use bounded outcomes and provider kinds. The trace exporter records stage spans without request content. For stream errors after output starts, clients receive an SSE error and the stream ends without a completion sentinel.

Chat text capture is off by default. A workspace administrator can enable it in **Settings → Edit workspace** and choose 1 to 30 days of retention. The default is seven days. Successful chat responses can store up to 16,384 combined characters of request and reply text, encrypted separately from request metadata. Private requests, private keys, privacy-first routes, embeddings, benchmark runs, tool messages, tool arguments and images are excluded. Capture replaces recognizable credentials and email addresses. Other sensitive content may remain in the text. Authorized administrators can open the captured chat from Request Explorer, and access is audited. Expired content is immediately unavailable and is removed by hourly maintenance. Shortening retention applies to existing copies. Turning capture off deletes existing copies from the live database. Backup retention follows the deployment's separate policy.

## Routing and adaptive selection

```mermaid
flowchart LR
    Registry --> Eligibility[Capabilities, token bounds, access, deployment, budgets, capacity]
    Input[Task and client constraints] --> Eligibility
    Eligibility --> Score[Normalize and score eligible models]
    History[Latency, reliability, quality priors, load] --> Score
    Score --> Sort[Rank with alias tie-break]
    Sort --> Chain[Apply manual or explicit fallback order]
```

The estimator uses serialized UTF-8 bytes divided by three, plus message framing. Tokenized embedding inputs use their token count. Explicit output limits are checked before dispatch. The default output allowance is capped at 256 and the model's configured limit.

Cost and predicted latency are normalized as `1 − value / largest eligible value`. If the largest value is zero, the component is one. Reliability and quality are bounded between zero and one. Availability is the fraction of provider concurrency capacity currently free. Policy weights are divided by their sum before calculating the weighted score. Single-objective policies assign all weight to a single component. Local-first promotes local candidates across score ranks. Privacy-first requires a provider marked private. Round-robin rotates over stable alias order. Weighted round-robin assigns a configured number of consecutive slots to each model.

Task classification uses explicit hints, structured or multimodal input, then a small set of keywords from the last user message. Adaptive routing blends configured latency and reliability priors with per-task EWMA observations using `alpha = 0.15`. The prior is weighted `5 / (5 + observations)`, and recent P95 uses the last 128 latencies. In adaptive mode a seeded epsilon-greedy variant explores only eligible candidates. Its exploration probability is configurable from zero to 0.25. The seed incorporates request context and the client-provided experimentation seed. Exploration favors candidates with fewer observations and avoids emphasizing persistently unreliable providers. Normal routing uses the same normalized operational score as its exploitation reward. Administrator quality scores are explicit priors. Isolated experiment labels are measured against reference answers and are kept separate from live model configuration.

## Failover, budgets and caching

```mermaid
stateDiagram-v2
    [*] --> Closed
    Closed --> Open: Failure threshold or Retry-After
    Open --> HalfOpen: Cooldown elapsed
    HalfOpen --> Closed: Required successful probes
    HalfOpen --> Open: Retryable probe failure
```

```mermaid
flowchart LR
    Plan[Ranked candidate] --> Slot[Atomic capacity check]
    Slot --> Lock[Lock workspace budget transaction]
    Lock --> Deny[Reject if funds are insufficient]
    Lock --> Reserve[Insert reservation]
    Reserve --> Provider
    Provider -->|Usage supplied| Actual[Record reported usage]
    Provider -->|Ambiguous or usage missing| Estimate[Reconcile conservatively]
    Provider -->|Definitely unbilled error| Release[Release amount]
```

HTTP rate limits use Redis fixed UTC-minute windows and atomic watch-and-update transactions over tenant/key and provider/model keys. Each replica serializes transactions with overlapping keys locally to reduce Redis contention during bursts. Fixed windows allow bursts at the boundary. Concurrent permits expire after the configured deadline with a grace interval. The provider circuit permits bounded half-open probes. Upstream policy and safety errors end the attempt chain. Connection failures eligible for retries back off with jitter. Timeout and ambiguous network or server outcomes are conservatively accounted and go to an eligible fallback before output begins. Retry-After can put a provider into cooldown while the gateway tries other eligible providers.

Budgets can apply daily or monthly to a workspace, project or key. The lock and reservation serialize admission against concurrent spend. Each attempt stores the input, output and cached-token price snapshot. Money is computed with `Decimal`, with tier prices in USD per million tokens. Usage reports distinguish provider-reported and gateway-estimated values. Mock charges are simulated and marked estimated. Missing or ambiguous billable usage remains estimated until an operator reconciles it outside the gateway. Token estimates are conservative heuristics and provider-reported usage can exceed a reservation, so upstream provider spending controls are still required for a strict invoice cap. Active requests abandoned by a process are marked interrupted during periodic maintenance and their reservations are treated as estimated spend.

The Budgets page displays active spending and recent warning events. The gateway records a warning when an accepted reservation brings the budget to or above its configured threshold. It counts reported, estimated and held amounts against the threshold and deduplicates warnings within the budget's UTC period while the audit event is retained.

Exact caching requires key permission, a nonzero policy TTL and a request with `mesh.cache=true`. Cache identity includes workspace, project, chosen model, request data, resolved catalog and policy revision, and invalidation version. Requests with tools, streaming or a private requirement bypass exact caching. The cache replays output across equivalent calls, including stochastic output. Redis should have a configured memory ceiling. Use `noeviction` for the shared coordination instance so security and admission keys are preserved. Entries are limited to 256 KiB and age out via TTL. The gateway applies eligibility checks even for existing cached results.

Semantic caching is optional and requires PostgreSQL with pgvector and database privileges to initialize the cache schema. Add a zero-priced private embedding model allowed by the inference key, set `semantic_embedding_model`, choose a policy TTL and cosine threshold, and opt in with `mesh.cache=true`, `mesh.semantic_cache=true` and `mesh.task="creative"`. It applies only to single text prompts without a system message, tools, structured output, or private generation constraints. The embedding is routed and accounted separately on the same key and therefore needs additional request capacity. The stored vector and response are opt-in cached content. A cache lookup uses cosine distance and exact tenant, project, model configuration and generation compatibility. A failed lookup or embedding degrades to live inference. Invalidating the project swaps namespaces until stored records expire.

## Authentication and administrative API

```mermaid
flowchart TD
    Credentials --> Argon2[Verify Argon2 password]
    Argon2 --> Opaque[Create opaque administrative session]
    Opaque --> Role[Authorize owner, admin or viewer]
    Generated[Generated inference key] --> Hash[Compare keyed digest and check expiration]
    Hash --> Scope[Authorize tenant, project and model constraints]
```

Inference keys and administrative sessions use different token types. Bootstrap ownership is created once. Changing the bootstrap environment does not rotate an existing account's password. Workspaces are administered independently. A deployment owner can create a tenant and its initial administrator. An administrator can create or update viewer and administrator accounts in the current tenant. Administrative tokens expire after eight hours and are revoked at logout or when the account's password changes. The console retains the administrative session only in the tab's session storage. Keys are returned in full only at creation and are stored as keyed hashes. Provider secrets are encrypted at rest and removed from administrative results.

| Endpoint | Operation |
| --- | --- |
| `GET /health`, `GET /ready`, `GET /metrics` | Liveness, storage readiness, instance metrics |
| `GET /v1/models` | Models available to the inference key |
| `POST /v1/chat/completions` | Chat, compatible tool calls, structured output and SSE |
| `POST /v1/embeddings` | Embeddings for text or supported token inputs |
| `POST/GET/DELETE /admin/session` | Sign in, read session, sign out |
| `GET /admin/tenants`, `POST /admin/tenants/{id}` | List workspaces or create a workspace |
| `GET /admin/members`, `PUT /admin/members/{id}` | Membership lookup and management |
| `PUT /admin/settings` | Workspace rate limits, concurrency, retention and chat content capture |
| `GET /admin/{providers,models,policies,projects,budgets}` | Tenant catalog and current budget balances |
| `PUT /admin/{providers,models,policies,projects,budgets}/{id}` | Update catalog item |
| `POST /admin/providers/{id}/check` | Active provider connection test |
| `GET/POST /admin/keys`, `DELETE /admin/keys/{id}` | Create, list and revoke inference access |
| `POST /admin/routing/simulate` | Run the same routing engine without provider dispatch |
| `GET /admin/requests`, `GET /admin/requests/{id}` | Filter, paginate, export and inspect request records |
| `GET /admin/requests/{id}/content` | Administrator access to unexpired captured chat text with an audit entry |
| `GET /admin/budget-events` | Recent workspace budget warnings for administrators |
| `POST /admin/requests/{id}/feedback` | Record an explicit labeled quality score |
| `POST /admin/password` | Change the current account password and invalidate its sessions |
| `GET /admin/analytics`, `GET /admin/audit` | Tenant telemetry and change history |
| `POST /admin/cache/{project}/invalidate` | Invalidate a project cache namespace |
| `GET/POST /admin/benchmarks`, `GET /admin/benchmarks/{id}` | Queue, list, inspect and export mock or live jobs. Add `?format=csv` to export per-policy measurements |

The optional `mesh` request object supports `task`, `private`, `provider`, `deployment`, `max_cost`, `max_latency_ms`, `cache`, `semantic_cache`, `seed` and `extensions`. Provider-specific extension objects are limited to `gemini.google`, `openrouter.reasoning`, and `custom.vendor_options`. Unsupported feature combinations fail eligibility checks. Extend adapters by declaring request compatibility, provider-specific request and response conversion, and upstream error semantics with controlled HTTP contract tests.

## Client integration

RAGForge can use a ModelMesh inference key by pointing its OpenAI-compatible client at `http://modelmesh:8000/v1` and selecting a registered model or automatic policy. Its embedding alias must resolve to the same embedding model and vector dimensionality used to build the index. ModelMesh has no dependency on RAGForge.

For Ollama, configure an exact origin such as `http://host.docker.internal:11434` for a trusted Windows development instance, then register its `/v1` base URL and model names. The explicit private flag controls whether the registry allows that deployment for private requests.

## Benchmark jobs and spending limits

Benchmark Studio defaults to **Isolated mock providers**. Mock policies run on a separate gateway and SQLite database. Each policy starts with independent routing state and uses the same seeded input sequence. Failure Laboratory can inject faults only in this isolated mode. Reference evaluators support exact string matches, normalized classification, numeric equality and parsed JSON equality.

For live inference, register the provider and its models first. Select **Configured providers** and supply an explicit model allowlist, billing project, maximum output tokens and positive spending limit in USD. Use positive input and output prices for hosted models. A deployment marked local can have a zero tariff. Prompts go to the selected providers and reference answers stay with the gateway. Submit the same fields through `POST /admin/benchmarks` or pass them to `modelmesh benchmark run --config`. Adapt the model IDs in this example to your workspace.

```json
{
  "mode": "live",
  "models": ["registered-chat"],
  "project": "default",
  "budget": "0.25",
  "max_tokens": 32,
  "policies": ["cheapest", "fastest", "balanced"],
  "workload": 4,
  "concurrency": 1,
  "dataset": [{"prompt": "Reply with OK.", "expected": "OK"}]
}
```

The gateway shares each live job's limit across all its requests, policies, retries and replicas. Before dispatch it reserves the configured input tariff at the model's full context window plus the configured output-token cap. Reported usage reconciles that reservation. Ambiguous calls hold their reservation or count it as estimated spend. Tenant and project budgets remain in effect. Reports separate reported, estimated and reserved amounts. The cap applies to ModelMesh accounting at registered tariffs. Configure a provider-side spending limit if the vendor's invoice can include charges outside those tariffs.

Each replica runs a database-backed worker. PostgreSQL row locks and renewable leases prevent replicas from claiming the same job. On restart, workers resume completed mock policies and completed live samples from durable checkpoints. The worker reruns only an unfinished mock policy. A live sample recorded as started is never sent again because its provider may have accepted the call. Later samples continue when funds and capacity allow. Pending jobs expire 24 hours after submission. Model or provider configuration changes invalidate an approved live job before further dispatch. Job prompts and reference answers are encrypted while needed for recovery. Checking status or downloading the report does not expose them.

The Locust workload can exercise a running deployment with a mock-enabled inference key. For high concurrency tests, configure key, workspace and mock provider concurrency and rate limits intentionally.

## Verification limits and production considerations

- Live provider calls have cost and credentials requirements. Contract fixtures verify the implemented wire shapes without paid accounts.
- Estimated budget reservations cannot guarantee final upstream invoices. Use provider-side spend limits alongside ModelMesh.
- Request and attempt history is retained for at least 32 days to preserve monthly budgets. Workspace retention governs audit records and longer request retention. Aggregate analytics cap response work to 10,000 requests and 30,000 attempts per query and report truncation.
- Live benchmarks share the selected providers' operational routing state and vendor quotas. They exercise registered tariffs, so reconcile actual vendor invoices when validating a production deployment.
- Tenant members use local password accounts. SSO, per-user multi-tenant memberships, key editing and external notification delivery are outside the current implementation.
- Redistribution of Docker images and packages is a separate release action. No cloud account or model is provisioned by this repository.
