# Implementation checklist

- [x] Verify clean migrations and offline mock chat, embeddings, and SSE.
- [x] Test OpenAI SDK compatibility, adapter contracts, and capability filtering.
- [x] Exercise explainable routing, retries, failover, shared rate limits, and concurrent budget reservations.
- [x] Verify tenant and exact-cache isolation. Record measured baseline and recovery experiments.
- [x] Exercise administrative and inference workflows in the console and SDK.
- [x] Run backend checks, the frontend production build, and Playwright against the standalone console.
- [x] Run Docker Compose and container image builds in GitHub Actions.
- [x] Run the optional pgvector integration against an enabled PostgreSQL server.
- [x] Verify live inference and benchmarks against a real OpenAI-compatible local model.
- [ ] Validate live hosted model capabilities with configured vendor credentials.
- [x] Add explicitly budgeted real-provider experiments and durable job resumption.
- [x] Verify opt-in chat capture, expiry, privacy-first routing and budget warning history.
