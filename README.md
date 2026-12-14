# ModelMesh

ModelMesh is a self-hosted LLM gateway with an OpenAI-compatible API. Register cloud and local models in one place, apply tenant and project controls, and route each request by estimated cost, observed latency, reliability, quality, and provider capacity.

See the dashboard preview and compare measured routing policies on the [ModelMesh project site](https://devlm7.github.io/ModelMesh/).

## Quick start

Python 3.11+ and Node.js 22 are supported. The Docker images use Python 3.12 and Node.js 22. The local mock providers require no cloud account.

1. Copy `.env.example` to `.env`. Generate three fresh URL-safe values for `MM_SECRET`, `MM_ADMIN_PASSWORD`, and `MM_DB_PASSWORD`. Keep the secret stable across gateway replicas and restarts.

   ```sh
   python -c "import secrets; print(secrets.token_hex(32))"
   ```

2. Start the stack with PostgreSQL and Redis.

   ```sh
   docker compose up --build --wait
   ```

3. Open the [dashboard](http://localhost:3000). Sign in to workspace `default` as `MM_ADMIN_USER`, using the configured administrator password. In **API Keys**, create a key with **Allow simulated providers** enabled. Use the key in **Playground** or set `MM_API_KEY` in the shell for the examples. `MM_DEMO=true` registers two labeled mock models on the first bootstrap.

   ```sh
   curl http://localhost:8000/ready
   curl http://localhost:8000/v1/models -H "Authorization: Bearer $MM_API_KEY"
   curl http://localhost:8000/v1/chat/completions \
     -H "Authorization: Bearer $MM_API_KEY" \
     -H "Content-Type: application/json" \
     -d '{"model":"auto","messages":[{"role":"user","content":"Summarize HTTP connection pooling."}]}'
   ```

   On PowerShell use `curl.exe` and `$env:MM_API_KEY`. JSON can also be sent with `Invoke-RestMethod`.

### Local development without Docker

The gateway uses SQLite and process-local coordination when PostgreSQL and Redis are unspecified. Create the same `.env` before starting it. Keep Uvicorn to one worker in this mode.

```sh
uv sync --locked
uv run modelmesh migrate
uv run modelmesh serve
```

In a second terminal:

```sh
cd frontend
npm ci
npm run dev
```

The dashboard forwards requests under its own origin to `MM_BACKEND_URL`, defaulting to `http://127.0.0.1:8000`. The API serves [interactive OpenAPI](http://localhost:8000/docs) and [OpenAPI JSON](http://localhost:8000/openapi.json).

![ModelMesh dashboard with measured mock-provider telemetry](docs/dashboard.png)

## What the platform does

- Serves chat, SSE streaming chat, embeddings, and model discovery through a pooled asynchronous gateway.
- Filters candidates by capability, token limits, key permissions, deployment, budgets and capacity before scoring.
- Offers explicit model selection, ordered fallback chains, round-robin, weighted round-robin, cost, latency, reliability, quality, balanced, local-first, privacy-first and adaptive policies.
- Coordinates provider admission, circuit breakers and rate limits across replicas with Redis. Reserves each billable attempt in PostgreSQL before dispatch.
- Stores tenant-scoped request explanations, token usage sources, price snapshots, spend and audit records. The dashboard reads those records directly.
- Runs isolated mock benchmarks, outage recovery experiments, and live-provider benchmarks with an explicit USD limit. Jobs resume from persisted checkpoints after a restart. Reports support JSON and CSV export.
- Provides namespaced, opt-in exact caching and an optional pgvector-enabled semantic cache for explicitly marked creative requests.

## Providers

Register a provider and its models in **Providers** and **Models**. The model ID is the API alias, while **Upstream model ID** is the identifier the provider expects. Configure actual input and output pricing in USD per million tokens, the effective date, and the model's verified capabilities. Hosted providers require positive pricing for at least one direction.

| Adapter | API | Capability notes |
| --- | --- | --- |
| Deterministic mock | Built in | Chat, SSE, embeddings, JSON object mode, latency and failure controls |
| OpenAI | Chat Completions and Embeddings | Configure tools, legacy functions, structured output and images per model |
| Gemini | OpenAI-compatible endpoint | Configure chat, SSE, embeddings and compatible features per model |
| Anthropic | Native Messages API | Chat, SSE, leading system messages, tool calls and images. Anthropic structured output and embeddings are unavailable through this adapter |
| Groq | OpenAI-compatible endpoint | Chat and SSE, with tool and structured-output capabilities configured per model |
| OpenRouter | OpenAI-compatible endpoint | Chat, SSE and embeddings where the upstream model supports them |
| Ollama | OpenAI-compatible endpoint | Chat, SSE and embeddings for configured models. Add its exact origin to `MM_ALLOWED_ORIGINS` |
| Custom | OpenAI-compatible endpoint | Configure the endpoint origin and supported operations explicitly |

Cloud and local-provider contracts are covered with controlled HTTP responses. Live provider accounts, models and modality combinations require deployment validation. See [OpenAI](https://developers.openai.com/api/reference/resources/chat), [Gemini](https://ai.google.dev/gemini-api/docs/openai), [Anthropic](https://platform.claude.com/docs/en/api/messages/create), [Groq](https://console.groq.com/docs/openai), [OpenRouter](https://openrouter.ai/docs/api_reference/overview) and [Ollama](https://docs.ollama.com/api/openai-compatibility).

### Client integrations

Use `base_url=http://localhost:8000/v1` and the generated inference API key in existing OpenAI-compatible integrations. Pass `model="auto"` for the project's default route or `model="auto:cheapest"` for the cost preset. A registry model ID pins the first choice. An explicit fallback list in the policy governs alternatives.

```sh
uv run modelmesh health --ready
uv run modelmesh models list
uv run modelmesh chat "Explain retry storms." --model auto:balanced --stream
uv run modelmesh routing inspect REQUEST_ID
uv run modelmesh benchmark run --config benchmarks/failure.json
uv run modelmesh benchmark results EXPERIMENT_ID
```

Administrative CLI operations use `MM_SESSION`, returned by `POST /admin/session`. See the [examples](examples) for Python, official OpenAI clients, TypeScript retrieval, LangChain tools, and the [RAGForge integration](docs/platform.md#client-integration).

For live benchmarks, select **Configured providers** in Benchmark Studio or submit a JSON specification with the CLI. [Live benchmark configuration and spending limits](docs/platform.md#benchmark-jobs-and-spending-limits)

### Documentation

- [Architecture, operations, API, algorithms, and limitations](docs/platform.md)
- [Verification and benchmark results](docs/verification.md)
- [Implementation checklist](docs/checklist.md)
- [Contributing](CONTRIBUTING.md)
- [Security](SECURITY.md)
- [MIT license](LICENSE)
