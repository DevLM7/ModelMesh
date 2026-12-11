# ModelMesh verification report

ModelMesh is a working self-hosted gateway and operator console with a deterministic mock route for offline development. Verification covered the HTTP entry points, storage integrations, tenant boundaries, billing, live console workflows, client contracts and measured mock experiments.

## Repository map

| Path | Contents |
| --- | --- |
| `backend/modelmesh/` | FastAPI application, SQL models, providers, routing, accounting, Redis coordination, SDK and CLI |
| `backend/modelmesh/migrations/`, `backend/tests/` | Packaged Alembic schema and backend test suites |
| `frontend/app/`, `frontend/tests/` | Next.js console and Playwright tests |
| `benchmarks/`, `examples/` | Isolated benchmark runner, Locust workload and integration examples |
| `infrastructure/`, `compose.yaml`, `.github/workflows/` | Local observability, service startup and CI |
| `uv.lock`, `frontend/package-lock.json` | Resolved dependency versions |

Installation and environment configuration are in the [README](../README.md). The [platform guide](platform.md) covers routes, supported provider operations, scoring, security, storage and production setup.

## Baseline automated verification

| Check | Result |
| --- | --- |
| Backend suite with portable PostgreSQL 19.0 and Redis 8.12.2 for Windows | 48 passed, 1 skipped. The skipped check needs the pgvector extension |
| Overall statement coverage | 79.09% |
| Routing, provider adapters, gateway orchestration, shared state | 89%, 79%, 82%, 99% |
| Accounting storage and authentication | 97%, 87% |
| Alembic | Upgrade, schema check and downgrade passed on SQLite and PostgreSQL |
| Shared storage | Two gateway instances enforced the same Redis limits and PostgreSQL budget |
| Provider boundaries | OpenAI SDK chat, models, embeddings and SSE passed against the gateway. Cloud and local adapters passed controlled HTTP contract tests |
| Dashboard | ESLint for the changed files, TypeScript, the Next.js production build and three standalone Playwright workflows passed. The benchmark workflow verified the latency comparison chart |
| Python distribution | Clean locked installation and wheel and source archive builds passed. The installed wheel migrated a fresh SQLite database and served a streaming mock response through the CLI |
| Dependency advisories | Python runtime lock and npm install audit each returned zero known advisories |
| Docker Compose | YAML parsed. Docker Engine and the Compose CLI were unavailable on this Windows host |

The [coverage data](coverage.json) includes per-file results. The 85% target was met in routing, storage, authentication and coordination. Provider adapters and orchestration fell below that target in the recorded full suite.

## Live benchmarks and durable jobs

Live runs require a model allowlist and a positive USD limit. The gateway reserves a conservative amount per attempt against one limit for the entire run, including retries and fallback. Reports show ledger amounts for provider-reported usage, estimated charges, and open reservations. The limit uses registered model prices and cannot enforce a provider's external invoice.

Restart verification covers worker lease contention, reuse of completed samples, recovery of unstarted work, and preservation of reservations for interrupted calls. A replacement worker records an interrupted sample without sending the same request again.

The follow-up backend suite passed all 59 tests with 81% statement coverage. It used native PostgreSQL 16.15, pgvector 0.8.6 and Redis 8.12.2. It exercised the new jobs on SQLite and PostgreSQL, Alembic upgrade and downgrade on both databases, and pgvector similarity, expiry and workspace and project isolation. [pgvector installation notes](https://github.com/pgvector/pgvector#installation-notes)

The Next.js production build and all three standalone Playwright workflows passed, including live benchmark configuration and validation. A separate development-mode browser run timed out at sign-in on this host.

Direct chat and SSE passed against the OpenAI-compatible endpoint of a real local llama.cpp server running SmolLM2-135M-Instruct. The JSON and streaming benchmark jobs each completed four out of four samples and reported 172 tokens. Both used a $0.02 job limit and a zero-cost local tariff. JSON and CSV downloads passed. [llama.cpp release](https://github.com/ggml-org/llama.cpp/releases/tag/b13171) · [SmolLM2 model](https://huggingface.co/bartowski/SmolLM2-135M-Instruct-GGUF)

The standalone Docker Compose CLI accepted the resolved configuration. GitHub Actions built the backend and frontend images, started Compose and passed both gateway and console HTTP health checks. [GitHub Actions image and Compose job](https://github.com/DevLM7/ModelMesh/actions/runs/48794248231/job/150015097969)

## Completion checks

The completion changes add encrypted workspace opt-in chat text capture, configurable expiry and audit records for reads and budget warnings. Tests cover JSON and SSE capture, credential redaction, viewer and workspace isolation, disabling capture, shortened retention, privacy-first cache bypass and warning deduplication under concurrent requests.

The native PostgreSQL, pgvector and Redis integration pass ran 63 backend tests with 80% statement coverage. The redaction refinement added one focused test afterward.

The security diff review found a costly synchronous redaction pattern before publication. The follow-up bounds header and email matches and starts token searches at token boundaries. It also fetches captured text afresh when the operator reopens it.

## Routing benchmarks

The harness used Python 3.11.5, SQLite, in-process ASGI transport, eight reported logical processors and two concurrent requests per policy. Each policy ran the same 12-case seeded mock workload. Latency is the client-observed end-to-end measurement. Gateway overhead is the recorded request duration minus instrumented upstream attempt duration.

| Policy | Successful | Requests/s | P95 latency | P95 overhead | Simulated USD cost |
| --- | ---: | ---: | ---: | ---: | ---: |
| Round-robin | 12/12 | 4.718 | 526.704 ms | 384.426 ms | 0.00025536 |
| Least cost | 12/12 | 3.424 | 812.857 ms | 558.714 ms | 0.00010560 |
| Lowest latency | 12/12 | 3.677 | 714.401 ms | 490.121 ms | 0.00039600 |
| Balanced | 12/12 | 5.267 | 534.159 ms | 339.045 ms | 0.00010560 |
| Adaptive | 12/12 | 5.896 | 475.260 ms | 250.348 ms | 0.00010560 |

The 30 ms overhead target was missed on this run. The small, single-host, fixed-response workload establishes repeatable comparisons under a configured simulation and does not establish a production speedup or real response quality. See the [raw baseline report](benchmark-baselines.json).

## Failure recovery

Eight of eight requests completed during a controlled outage with the fastest policy and one concurrent worker. One request used fallback after a mock outage. The provider circuit was half-open immediately before the recovery probe and closed after the probe. Recovery took **1,453.016 ms** from restoration through the successful probe and observation. The total cost was **0.00014 simulated USD**. See the [raw recovery report](benchmark-recovery.json).

## Concurrent mock load

The load harness released 500 requests together against one gateway using PostgreSQL, Redis and a 15 ms mock provider. The request deadline was 120 seconds and the client timeout was 105 seconds. The ASGI client ran in process on the same Windows host.

| Run | HTTP 200 | HTTP 503 | Duration | Successful req/s | Successful P95 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Initial | 85 | 415 | 64.485 s | 1.318 | 63,927.784 ms |
| After serializing overlapping Redis transactions within each replica | 500 | 0 | 61.493 s | 8.131 | 61,032.499 ms |

The second run completed all 500 offered requests. Its tail latency is substantial and these in-process results do not establish production throughput. See the [initial burst](load-initial.json) and [repeat burst](load-test.json). A separate short Locust ramp reached 500 spawned users and recorded zero completions. That run is inconclusive.

To repeat the burst, set `MM_LOAD_DATABASE` to an empty disposable `postgresql+asyncpg://` database and `MM_LOAD_REDIS` to an empty disposable Redis database. Run `uv run python benchmarks/burst.py --output benchmark-output/burst.json`. The harness writes test data to both databases.

## Security review

- Reviewed tenant scope on keys, catalog records, explanations, feedback, analytics and budgets. Cross-tenant request inspection and key revocation were rejected in integration tests.
- Verified provider credentials are encrypted in storage and omitted from administration responses. API keys are returned once and stored as keyed digests. The SSRF tests reject unapproved origins and URL authority tricks. Custom endpoints still depend on trusted deployment DNS and network egress controls.
- Verified that a provider safety error stops automatic fallback, a partial stream does not restart, and disconnect cleanup reconciles attempts and releases capacity.
- A dependency audit flagged the original cryptography lock. The lock was updated to cryptography 50.0.2 and the subsequent advisory scan returned zero known Python runtime advisories.
- Next.js development startup generated a managed frontend AGENTS.md during verification. Agent-file generation was disabled and that generated file was removed. The original global AGENTS.md hash matched the initial read.

## Remaining verification and scope

Live hosted-provider calls still need configured credentials. The hosted-provider suites use controlled HTTP fixtures. The live local check exercised the custom OpenAI-compatible adapter. The Ollama-specific endpoint was covered by contract tests.

External budget-alert delivery, SSO and advanced evaluation plug-ins remain optional enhancements.

Before production use, run Compose in a Docker environment, verify the models and rates registered for your provider accounts, repeat load tests on your target deployment, and set provider-side spending caps, TLS and egress policy.
