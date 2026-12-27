# Relay

Relay is my project for the India AI Open, Round 2 (AI Engineer — Scale). I'm building a small AI gateway that lets applications use a single OpenAI-compatible endpoint instead of integrating every model provider separately.

The idea came from a practical problem: when multiple teams use LLMs, someone needs to track costs, keep prompts consistent, protect customer information and handle provider outages. I wanted those responsibilities to sit in the gateway without making every application rewrite the same logic.

This is the first local implementation. The dashboard and refund agent use deterministic test providers by default. Azure, Gemini and Groq are supported through configurable HTTP adapters; real provider calls and the public deployment still need verification.

## Stack

- Python 3.12, FastAPI and HTTPX for the gateway and control plane
- Redis for team configuration, rate limits, budget reservations, caching, queues and circuit state
- Redis Streams and SQLite (WAL) for asynchronous trace storage
- FastEmbed for live semantic embeddings; deterministic embeddings in local test mode
- A lightweight HTML and JavaScript console
- Docker Compose and Caddy for deployment
- Optional Azure Monitor / Application Insights export

I chose SQLite for this first release instead of provisioning PostgreSQL and pgvector. Redis holds a bounded set of vectors per cache bucket. This makes local setup easier and keeps the application portable across clouds. I would move trace storage and semantic indexing to PostgreSQL as the workload grows.

## Run locally

You need Python 3.12 and a dedicated Redis 6.2+ instance on localhost:6379. From the root of the repository:

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt openai
cp .env.example .env
bash local.sh
```

Open http://127.0.0.1:8000.

There is no shared test username or password. With `EVAL_HOOKS=1`, the console creates a separate sandbox team and API key for each session. Use **Team settings** to copy or rotate the key. Set a random `ADMIN_KEY` in the local .env if you want to view spend across teams; leave it blank to disable the report.

You can also start the services using Docker Compose v2:

```bash
cp .env.example .env
docker compose up --build -d
```

Then open http://localhost. Docker Compose uses persistent volumes for Redis and traces. It has not been run in the development environment yet.

## Try the main flows

1. **Playground:** ask "What is the refund policy?" twice. The second request should hit the cache; try a new team to see that cached responses are isolated.
2. **Resilience:** pick a provider under Simulate outage. The next request bypasses the cache and skips the selected provider. Open the trace to see where the request went.
3. **Team settings:** block a topic, change the routing policy, reduce the budget or RPM limit. The quality policy uses manually assigned provider scores (higher is better).
4. **Experiments:** run the two sample prompts on the sample dataset. Add a prompt containing `{input}`, compare versions, promote one and enable the promoted prompt in the Playground. No deployment is needed for promotion or rollback.
5. **Refund agent:** check order 1042 and confirm its simulated ₹349 refund. Order 1043 is ineligible. Confirmation is a deterministic server-side action, not an LLM decision.
6. **Overview:** inspect the latest 200 trace records, latency, error rates and cumulative team spend. In test mode, usage and costs are synthetic.

## API

The endpoint uses bearer authentication and the OpenAI Chat Completions format. These commands work with the local fixture setup:

```bash
BASE=http://127.0.0.1:8000
curl -sS "$BASE/api/eval/providers"
KEY=$(curl -fsS -X POST "$BASE/api/eval/team" -H 'Content-Type: application/json' \
  -d '{"rpm":30,"budget_inr":5,"blocked_topics":["politics"]}' | python -c 'import json,sys;print(json.load(sys.stdin)["api_key"])')
curl -N "$BASE/v1/chat/completions" -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' -H 'X-Tomato-Chaos: fail-provider=mock-east' \
  -d '{"model":"auto","stream":true,"messages":[{"role":"user","content":"Hello"}]}'
```

The chaos header is request-scoped and only enabled when `EVAL_HOOKS=1`. Use a name returned by the providers endpoint in live mode. Unknown model names route according to the team's policy.

The gateway supports a text-only, single-choice subset of Chat Completions with function tools, SSE and inline JSON schema validation. Structured-output streams are buffered so the result can be validated first. Ordinary live responses are streamed incrementally. A schema repair can incur another provider charge.

## Deploying Relay

Planned public URL: https://relay.vaditya.in (not deployed yet).

The deployment is deliberately cloud-independent. I use a dedicated Linux host with Docker Compose for a single origin, SQLite on a local persistent volume and Redis AOF on a separate persistent volume. Azure inference and telemetry are optional. Deployment requires an eligible host that can remain online for the competition review window.

### Deploy the deterministic demo first

1. On the dedicated Linux host, check out the tested Git revision. Confirm Docker Compose v2, persistent disk, and firewall rules for inbound TCP 80 and 443. Restrict SSH to administrators. Do not open Redis, the console, the agent or the gateway ports.
2. Run `umask 077; cp -n .env.example .env`. Keep `LIVE=0`, `DEMO=1` and `EVAL_HOOKS=1`. Leave `ADMIN_KEY` blank unless the operator spend view is needed. Use the host's private secret storage for credentials.
3. With `SITE=:80`, run `docker compose config --quiet` and `docker compose up --build --wait`. Verify `/health`, `/api/info` and the dashboard on the origin. The health endpoint checks Redis and the SQLite trace table. Status 503 indicates that storage is unavailable.
4. Once the origin is working, check that Cloudflare has no existing record for the Relay hostname. Add only a DNS-only `A` record for `relay.vaditya.in` pointing to the public origin IP. Set `SITE=relay.vaditya.in` and apply with `docker compose up -d --wait`. Caddy obtains and renews the public certificate and redirects HTTP to HTTPS. If a scoped proxy is added later, verify trusted proxy handling and strict origin TLS before enabling it. This direct TLS setup does not need zone-wide changes.
5. Verify HTTPS, demo mode and SSE from outside the host. Install test dependencies and run `BASE=https://relay.vaditya.in DIRECT=https://relay.vaditya.in python -c 'import test_relay; test_relay.main()'` against the demo. The separate local load test is intentionally excluded from this public check.
6. Monitor `/health`, service restarts, disk use and upstream availability through 31 January 2027. Back up the Relay Redis AOF and trace DB with SQLite's backup API or a consistent stopped-volume snapshot. Store backups privately.

To roll back on the Relay host, record the last known good Git revision, stop Relay's Compose project, check out that revision and run `docker compose up --build --wait` with the same Compose project name and .env. Keep the named volumes. For a DNS rollback, remove only the record created for Relay after recording its current value, or restore Relay's previous origin. The portfolio uses a separate deployment.

### Enable real LLM providers after approval

For Groq-first routing, set `GROQ_MODEL` to the primary model and use `GROQ_FALLBACK_MODELS`
for tested alternatives, in order. Each JSON object contains `model`, `input` and `output`,
with prices given in integer micro-INR per token. With alternate models configured, an
automatic request tries the Groq routes in order, then Gemini, then Azure if configured.
Explicit model and provider selections can move their match to the front. A Groq 429
puts that model on cooldown using `Retry-After`, so a request can continue to the next
model without repeatedly hitting the same limit. The limit on outgoing model spend
still applies across all attempts. `fail-provider=groq` skips every Groq model.

For this deployment, `GEMINI_PROXY_TOKEN` selects the private Gemini endpoint on
`ask.vaditya.in`. The Gemini API key remains in Cloudflare. The token is separate
from Relay team keys, and the proxy has its own 10-call-per-minute and 50-call-per-UTC-day limits.

1. Set `LIVE=1`, `DEMO=0` and retain `EVAL_HOOKS=1` only when competition evaluation is required. Provider keys must come from private secret storage. Start with staging before exposing real quotas.
2. Configure at least two real provider adapters (Gemini, Groq or Azure). Set their API keys, model names and input/output prices as integer micro-INR/token, numerically equal to INR per million tokens. Azure needs a base URL ending in `/openai/v1` and the deployment name. Choose models with function calling, streaming and usage reporting. Gemini and Groq together avoid relying on an active Azure subscription. Verify account quotas and price cards first; the local accounting is an estimate, not the provider invoice.
3. Ensure the host can download the FastEmbed BAAI/bge-small-en-v1.5 model on first startup. For optional Azure telemetry, set `APPLICATIONINSIGHTS_CONNECTION_STRING` and verify the trace worker exports redacted request metadata.
4. Keep Caddy as the only public endpoint. The Compose console trusts a client address header that Caddy overwrites. A direct local console ignores that header.
5. Review the global `DAILY_MICRO_INR` ceiling (defaults to ₹25 per UTC day), team limits and provider-side spend caps before enabling public sandbox creation. The daily accounting ceiling cannot guarantee the provider's invoice. Keep secrets out of Git and use only synthetic data.
6. Run `docker compose config --quiet` and `docker compose up --build -d`. Check service health and the gateway logs. Open the deployment in an incognito browser.
7. With httpx installed, run `RELAY_URL=https://relay.vaditya.in python live_check.py` to check provider usage, streamed tools and chaos. This makes real, potentially billable requests. Test cache isolation, budgets, the agent and evals separately. Monitor uptime through 31 January 2027.

## Tests

With the fixture services running in an isolated Redis environment:

```bash
python test_wire.py
python test_relay.py
```

`test_wire.py` intercepts HTTP calls to simulate provider throttling, timeouts and service failures, including a circuit breaker opening. It does not contact real providers. `test_relay.py` exercises the running services with HTTPX and the OpenAI Python SDK. It expects the gateway on port 8100 and the console on 8000.

| Requirement | Status |
| --- | --- |
| M1 Gateway | Local SDK, streaming and tool-call tests completed in the original development environment. Live interoperability pending. |
| M2 Resilience | Local routing, chaos, retries and circuit tests completed. |
| M3 Budgets | Atomic token/INR reservations, RPM and 429 tests completed. Missing provider usage is estimated. |
| M4 Cache | Local vector lookup, threshold, TTL and team isolation tested with fixtures. Live embeddings pending. |
| M5 Guardrails | Pattern-based phone, email, Aadhaar and PAN redaction; blocked topics and JSON repair tested locally. |
| M6 Prompts and evaluations | Versioning, promotion and 2x2 comparisons tested with exact-match scoring. Live models pending. |
| M7 Observability | Local trace pipeline, team metrics and protected spend report. Azure export pending. |
| M8 Agent | Mock order lookup, eligibility, confirmation and idempotency tested locally. No real payments. |
| Additional features | Team controls, outage simulator and Hindi-digit normalization. MCP, A/B routing and shadow traffic are not implemented. |

### Load testing

The original local run completed 50 simultaneous fixture SSE requests:

| Metric | p95 |
| --- | ---: |
| Client end-to-end | 381.96 ms |
| Gateway trace timing | 287.47 ms |

Shared Linux host, Python 3.12, loopback, cold HTTP connections, deterministic providers, nearest-rank percentile. These numbers are from the earlier development run, not a live benchmark: the trace ends before buffered fixture chunks are replayed. The 50 ms overhead target has not been met. I would repeat the test with a timed upstream and separate time-to-first-byte from stream completion.

## What I would improve next

- Move trace storage to PostgreSQL and use pgvector for larger vector collections.
- Add job retries with claim/ack, queue retention and crash-time budget reconciliation.
- Make routing quality scores reflect actual eval results; add shadow traffic and A/B experiments.
- Improve cache safety for paraphrases and add stronger operator authentication.
- Measure gateway overhead under load and benchmark real providers.

See [ARCHITECTURE.md](ARCHITECTURE.md) for service boundaries, the request path, data model and trade-offs.

## AI usage

26 December 2026: ChatGPT/Codex assisted with the architecture, implementation, synthetic test cases, HTTP simulator, documentation, browser checks and load testing. No employer code or customer data was supplied.

27 December 2026: ChatGPT assisted with repository setup, reviewing the project archive, revising documentation, preparing the initial source commit and checking the repository. I still need to review every module, reproduce the tests and verify the live deployment before submitting.

27 December 2026: I used Codex to compare the archive with GitHub, check hosting eligibility, prepare the demo Compose deployment, review public sandbox creation limits and add CI checks for the proxy and persistent state.
