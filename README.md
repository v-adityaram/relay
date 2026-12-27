# Relay

[Live console](https://relay.vaditya.in/) · [Help](https://relay.vaditya.in/#help) · [Architecture](ARCHITECTURE.md)

I built Relay for India AI Open Round 2, AI Engineer · Scale. The problem is familiar: when each team integrates models on its own, budgets, outages and prompt changes become harder to track. Relay puts those controls behind one OpenAI-compatible API. The mock refund assistant uses the same gateway as any other client.

The public deployment runs on AWS Lightsail in Mumbai. Caddy serves HTTPS and Docker Compose runs the FastAPI services, Redis and two background workers. The live console uses **Groq and Gemini**. The local setup starts with deterministic fixtures and needs no model credentials.

## Try it

New visitors can choose **Explore the demo** or **Create a new team**. The read-only demo shows recorded live traces from a dedicated test team using synthetic prompts. Evaluation and refund examples are illustrative. Use the **Team** menu to jump back to a sandbox saved in the browser.

1. Open **Playground**. Try a short prompt, then select **Simulate outage → groq** to see an automatic request route to Gemini. That request bypasses the cache. Open **Traces** to see the attempts and outcome.
2. Try **“What is the refund policy?”** twice with the outage simulator off. An eligible repeat can be served from the team’s semantic cache. Choose **New team** to start with a separate key and cache.
3. In **Experiments**, compare two prompt versions on the sample dataset. Promote a version and enable **Apply promoted prompt** in Playground to try it without a deploy.
4. In **Refund agent**, try order **1042** for an eligible ₹349 mock refund and **1043** for an ineligible order. The server checks eligibility and requires explicit confirmation before issuing a mock refund reference. Repeating a confirmation returns the existing reference.
5. In **Overview**, compare latency using the percentile picker and follow the **Requests** card into Traces. **Team settings** holds the current team key and the limits for that sandbox.

With evaluation hooks enabled, **New team** creates a sandbox with its own key and trace history. The browser remembers teams by their Relay keys. Copy a key to reconnect on another device or use **Forget on this browser** to remove the browser’s copy. Groq and Gemini credentials stay on the server. Use synthetic prompts and orders in the public sandbox.

## Run locally

With Docker Compose v2, start the fixture stack from the repository root:

```bash
cp .env.example .env
docker compose up --build --wait
```

Open [localhost](http://localhost). The example environment enables fixture mode and the evaluation hooks. Compose keeps Redis data and SQLite traces in named volumes.

The Python-only setup requires Python 3.12 and a dedicated Redis 6.2+ instance on port 6379:

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt openai
cp .env.example .env
bash local.sh
```

Open [the local console](http://127.0.0.1:8000). The console proxies gateway calls in this setup. Set `ADMIN_KEY` privately to enable the operator’s spend report across teams. A blank value disables that report.

## API

Use the site’s `/v1` prefix as the base URL in an OpenAI-compatible client. The gateway supports text chat completions, SSE, function tools and inline JSON-schema output in its supported subset. Structured responses are validated before they are sent. A failed validation can trigger one repair attempt.

```bash
BASE=https://relay.vaditya.in
curl -fsS "$BASE/api/eval/providers"

KEY=$(curl -fsS -X POST "$BASE/api/eval/team" \
  -H 'Content-Type: application/json' \
  -d '{"rpm":30,"budget_inr":5,"blocked_topics":["politics"]}' \
  | python -c 'import json,sys; print(json.load(sys.stdin)["api_key"])')

curl -N "$BASE/v1/chat/completions" \
  -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' \
  -d '{"model":"auto","stream":true,"messages":[{"role":"user","content":"Say hello."}]}'
```

For a local run, set `BASE=http://127.0.0.1:8000` in the Python setup or `BASE=http://localhost` with Compose. To simulate a failure on one request, add `X-Tomato-Chaos: fail-provider=groq` on the live deployment or `fail-provider=mock-east` in fixture mode. The provider endpoint lists the accepted provider names. Team creation, provider discovery and chaos handling are controlled by `EVAL_HOOKS`.

## How the live service is configured

- **Routing.** For `auto` or an unknown model, Relay ranks providers by the team’s estimated cost, observed latency, or configured quality scores. It then expands the selected provider’s model alternatives. An explicit provider or model starts first when available. A Groq 429 puts that model on cooldown using `Retry-After`. The chaos header can skip every Groq model for one request.
- **Limits.** The public API admits up to 25 requests per IP per minute and 600 across the service per minute. Team-key request limits and team token and rupee budgets apply as well. Relay uses provider token counts when available and keeps a conservative reservation when usage is missing. The displayed cost is an estimate based on configured prices.
- **Storage.** Redis holds team state, prompt versions, quota counters and cached vectors. The trace worker writes to SQLite using WAL. Caddy terminates HTTPS and is the only public Compose service. Cloudflare provides DNS for the hostname.
- **Providers.** The competition instance runs with `DEMO=0` and `LIVE=1`. Groq is called directly and Gemini is reached through a private Cloudflare Worker route with a separate credential and its own limits. Azure OpenAI and Application Insights have optional configuration and were outside the live provider checks.

For another deployment, start with the fixture settings in [.env.example](.env.example). On a public Compose host, set `SITE` to the hostname, expose Caddy on 80 and 443, and keep the internal services on the Compose network. For real providers, supply two supported model configurations and store their credentials outside Git. FastEmbed downloads its model on the first live startup. Run `docker compose config --quiet` and `docker compose up --build --wait`, then check `/health`, `/api/info` and `/api/eval/providers`.

To roll back, use the previous tested revision with the same environment, Compose project and named volumes. A console-only release can be reverted by rebuilding and restarting the console service. Redis and SQLite volumes should be kept during a rollback.

## Verification

GitHub Actions runs the fixture contracts and a separate Compose job for public API limits and restart persistence. With the local fixture services running, the focused checks are:

```bash
python test_wire.py
python test_groq_chain.py
python test_relay.py
```

| Area | What was checked |
| --- | --- |
| Live gateway | HTTPS, team-key creation, streaming with usage, Groq and Gemini requests, and Groq-to-Gemini fallback with the chaos header. |
| Limits and guardrails | Fixture checks cover team budgets, per-key RPM, HTTP 429, pattern-based redaction, blocked topics and JSON-schema repair. A live per-IP check returned HTTP 429 on request 26. |
| Semantic cache | Fixture checks cover team isolation and hit behavior. The cache has a configurable TTL. Live mode uses FastEmbed with BGE small English embeddings. |
| Prompts and evaluations | Fixture runs cover two prompt versions across two providers and promotion without a deploy. The live console exposes the same workflow. |
| Tracing and agent | Live requests appear in Traces. Sample order 1043 was checked live. Fixture tests cover order 1042’s confirmation, rejection of ineligible orders and confirmation idempotency. |

`RELAY_URL=https://relay.vaditya.in python live_check.py` is a separate real-provider smoke test for maintainers. It consumes provider quota.

### Load test notes

An early local test completed 50 simultaneous fixture SSE requests. Client end-to-end p95 was **381.96 ms** and gateway trace p95 was **287.47 ms**. A later Compose benchmark also tested memory and 50 streams on native ARM64. The [benchmark branch](https://github.com/v-adityaram/relay/tree/benchmark/relay-memory-20261227) contains that harness and workflow.

The newer [50-stream CI benchmark](https://github.com/v-adityaram/relay/actions/runs/52131518616) measures each request against a timed mock upstream. The direct and gateway clients ran in the same Linux process with real local Redis. The per-request overhead subtracts only that request’s measured upstream waits. It includes ASGI service work but excludes public networking, live model latency and embedding on this cache-disabled workload.

| Measurement | P50 | P95 | P99 |
| --- | ---: | ---: | ---: |
| Direct first token | 20.70 ms | 21.20 ms | 21.32 ms |
| Direct end-to-end | 31.58 ms | 32.17 ms | 32.30 ms |
| Gateway first token | 92.99 ms | 94.58 ms | 96.42 ms |
| Gateway end-to-end | 117.30 ms | 119.53 ms | 120.02 ms |
| Gateway first-token overhead | 72.29 ms | 74.15 ms | 75.65 ms |
| Gateway end-to-end overhead | 83.31 ms | 85.91 ms | 87.41 ms |

All 50 streams completed with zero errors. Direct and gateway CPU time were 0.012 s and 0.122 s respectively, with a process peak RSS of 64.4 MiB. The [repeat CI run](https://github.com/v-adityaram/relay/actions/runs/52132255853) also completed 50/50 with zero errors. It measured 33.75 ms p95 first-token overhead and 39.89 ms p95 end-to-end overhead. It met 50 ms in that run. The difference between the two runs makes this a controlled measurement rather than a reliable service threshold.

To reproduce on Linux, install the standard requirements and run `DEMO=1 python benchmark_gateway.py` against a dedicated fixture Redis instance. CI profiles the same workload in a separate step so profiling does not affect the reported timings.

## Read-only MCP tools

For local MCP clients, install `requirements-mcp.txt` and configure Python to launch `relay_mcp.py` over stdio. Set `RELAY_TEAM_KEY` in the process environment. Set `RELAY_URL` only to point to a different trusted Relay instance. The default is the public deployment. No provider credentials are needed.

The tools read team usage, latency, provider routing availability, recent traces, prompt versions and evaluation summaries. `get_top_spending_teams(day="yesterday")` needs a separate `RELAY_ADMIN_KEY`. It ranks recorded trace estimates for the preceding UTC day. A team key cannot authorize that report. Run `python test_mcp.py` to check discovery and scope boundaries over stdio with local fixture credentials.

## Where the design can go next

The current single-host setup keeps deployment small and easy to reproduce. I would refine latency estimates with more observations, add durable eval job acknowledgement, and reconcile budgets after an interrupted process. If trace volume grows, partitioned PostgreSQL storage and a vector index would be worth testing. Shadow traffic and online A/B routing are outside the current implementation.

## AI usage

I used ChatGPT and Codex for architecture, implementation, synthetic fixtures, deployment, browser checks, benchmarking and documentation on 26–27 December 2026. They also assisted with the console, the routing correction and the optional MCP adapter. The repo uses synthetic sample orders and contains no employer source code or customer data.
