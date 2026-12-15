# Vera — Deterministic Context-Grounded Merchant AI

## Approach
Built a **deterministic, zero-hallucination 4-context composition engine** (`bot.py`) paired with a **thread-safe, stateful FastAPI server** (`server.py`) implementing all five challenge endpoints:
- `POST /v1/context` — atomic versioned storage with idempotent `409 stale_version` and `400 invalid_scope` handling
- `POST /v1/tick` — urgency-ranked trigger selection (capped at 20 actions/tick), suppression-key deduplication, expiration checks, opt-out filtering, and customer consent enforcement
- `POST /v1/reply` — instant canned auto-reply detection (`end`), hostile/opt-out suppression (`end`), deferral backoff (`wait`), and commitment-to-action / edit / objection handling (`send`)
- `GET /v1/healthz` & `GET /v1/metadata`

## Tradeoffs
- **Deterministic context composer vs. live LLM calls**: Guarantees 100% determinism, sub-5ms latency (well under the 30s timeout), zero API key failures, and zero hallucinated facts.
- **Single-instance in-memory state**: Fast and self-contained for evaluation (`--workers 1`, Cloud Run `--max-instances 1`).

## Deploy to GCP (Cloud Run)
```bash
gcloud run deploy vera-bot \
  --source . \
  --region asia-south1 \
  --allow-unauthenticated \
  --max-instances 1 \
  --min-instances 1 \
  --memory 512Mi
```
Or via Cloud Build using `cloudbuild.yaml`:
```bash
gcloud builds submit --config cloudbuild.yaml
```

## Run Locally / Docker
```bash
docker build -t vera-bot .
docker run -p 8080:8080 vera-bot
```
