# Relay architecture

[Live console](https://relay.vaditya.in/) · [Setup and API examples](README.md)

Relay runs as one Docker Compose project on an AWS Lightsail instance in Mumbai. Five application processes run separately: the gateway, control plane, refund agent, trace worker and evaluation worker. Caddy serves public HTTPS. The processes share a private Redis service and the control plane reads traces from SQLite. On the live instance, the gateway calls Groq directly and reaches Gemini through an authenticated Cloudflare Worker route.

```mermaid
flowchart LR
  Client["Browser or SDK"] --> Edge["Caddy · HTTPS"]
  Edge --> Gateway["FastAPI gateway"]
  Edge --> Console["Control plane and console"]
  Console --> Agent["Mock refund agent"]
  Agent --> Gateway
  Gateway --> Groq
  Gateway --> Proxy["Cloudflare Worker"]
  Proxy --> Gemini
  Gateway --> Redis["Redis · team state, limits and cache"]
  Console --> Redis
  Gateway -. async trace metadata .-> Stream["Redis Streams"]
  Stream --> Writer["Trace worker"]
  Writer --> SQLite["SQLite · WAL"]
  Console --> SQLite
  Console --> Jobs["Redis eval queue"]
  Jobs --> Evaluator["Evaluation worker"]
  Evaluator --> Gateway
```

## What happens on a request

Caddy checks public API limits before forwarding `/v1` to the gateway. It sets the client address from the incoming connection for the private limiter. The gateway resolves a bearer-key digest to the team, checks per-key RPM and applies the team’s blocked-topic policy and pattern-based PII redaction. Cache lookup and provider calls use the sanitized input. Traces store request metadata such as routing, latency, token counts and cost.

Relay reserves a conservative number of tokens and estimated micro-INR in Redis before each upstream attempt. Redis checks the team limits and the shared UTC-day spend limit atomically. Provider-reported token counts replace the reservation when usage is available. An interrupted attempt can leave an estimate that needs reconciliation. The rupee figure uses configured rates and may differ from the provider invoice.

An eligible cache hit returns from the gateway without a provider call. On a cache miss, a normal SSE response streams through the gateway. Schema-constrained output is buffered for validation and can get one repair attempt. A provider failure before the first stream event can lead to retry or fallback. After streaming starts, Relay ends an interrupted stream with an error to avoid replaying content or tool calls.

## Routing and provider health

Relay ranks eligible routes by provider first. Cheapest estimates the cost of the input and completion cap at the primary model’s configured rates. Fastest uses the last successful latency and a 500 ms initial estimate for unobserved providers. Quality scores are assigned by the team. Cost breaks ties for fastest and quality. After ranking, Relay expands Groq to its primary model and configured alternatives. An explicit provider or model moves to the front of its group and places that group first. Cooldown, circuit and chaos checks still decide whether each route can be attempted.

A Groq 429 places that route on cooldown. Retries for qualifying failures use jitter. After five qualifying failures, the circuit opens for 30 seconds and Relay skips that route. A recovery probe is limited to one in flight. Successful upstream responses clear the failure and probe state. The console labels the provider-level circuit **Routing allowed** or **Temporarily paused**. Individual fallback models have their own route state.

`X-Tomato-Chaos: fail-provider=groq` applies only to the request carrying it and skips all Groq routes. The live Gemini route has separate limits of 10 calls per minute and 50 per UTC day. The Gemini key stays in Cloudflare, and Relay authenticates to the route with a separate credential. The public API also has rolling limits of 25 requests per IP per minute and 600 across the service per minute, with a separate hourly guard for sandbox creation.

## Data and background work

| Store | What lives there |
| --- | --- |
| Redis with AOF | Team keys by digest, configuration, usage counters, circuit locks, response vectors, prompts, eval jobs and results, mock refund references. |
| Redis Streams | Buffered trace events containing request identifiers, attempts, route, usage, timing and status. |
| SQLite with WAL | One persisted record per trace ID, indexed by team and timestamp. |
| Compose volumes | Redis AOF, the SQLite database, the embedding model cache and Caddy certificate state. |

The request path hands trace metadata to a bounded in-process queue. A publisher moves it into Redis Streams. The trace worker commits events to SQLite and then removes them from Redis. A full queue or a process crash before publish can lose trace events. The console presents team spend and latency from the available data, including selectable percentiles for the latest 200 traces.

The optional local MCP server uses the same authenticated reads as the console. Team tools send a team key and return only that team’s metadata or aggregate results. The daily spend tool needs the operator key and groups stored trace estimates by team for a selected UTC day. Trace loss and missing usage can affect that report.

The evaluation worker compares two prompt versions across the first two configured providers. It uses exact-match scoring and records latency, estimated cost and errors. Eval calls use a short-lived team key and skip the semantic cache because they contain separate system and user messages. Jobs are popped from Redis, so a crash after the pop can require a manual requeue. Prompt promotion updates the team’s active version. The Playground expands variables when that option is selected.

The refund assistant has two synthetic orders and calls models through the gateway. The model can request an order lookup. The server validates the arguments, checks eligibility against the stored order and requires an explicit confirmation before it issues a mock refund reference. A Redis key scoped to team and order makes repeated confirmations idempotent.

## Cache decisions and scaling

Cache buckets are scoped by team, active prompt version, request settings, the configured model set and the preferred route. Fallback responses do not populate the preferred route’s cache. Before a request can enter the cache, Relay rules out tool calls, multi-turn inputs, identifiers, redacted data, dynamic terms, schema requests and chaos requests. Live mode uses BGE small English embeddings through FastEmbed. Each bucket holds up to 64 entries. Exact text matches can hit directly. Paraphrases must use ASCII text, share a recognized subject and the same intent words after removing common filler, and meet the team’s cosine-similarity threshold. Those checks reduce false hits and cannot guarantee semantic equivalence. A TTL of zero bypasses the cache.

The deployment uses SQLite and bounded Redis buckets to keep operations simple on one host. At higher traffic, provider quota, embedding CPU, Redis round trips and SQLite write contention are the first areas to measure. Trace partitioning, an indexed vector store and acknowledged job queues are possible next steps. Azure OpenAI and Application Insights are optional integrations. The verified live provider path uses Groq and Gemini.
