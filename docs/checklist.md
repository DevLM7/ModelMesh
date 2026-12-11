# Implementation checklist

- [x] Verify clean migrations and offline mock chat, embeddings, and SSE.
- [x] Test OpenAI SDK compatibility, adapter contracts, and capability filtering.
- [x] Exercise explainable routing, retries, failover, shared rate limits, and concurrent budget reservations.
- [x] Verify tenant and exact-cache isolation. Record measured baseline and recovery experiments.
- [x] Exercise administrative and inference workflows in the console and SDK.
- [x] Run backend checks, the frontend production build, and Playwright against the standalone console.
- [ ] Run Docker Compose and container image builds on a host with Docker Engine.
- [ ] Run the optional pgvector integration against an enabled server and validate live vendor model capabilities.
- [ ] Add explicitly budgeted real-provider experiments and durable job resumption.
