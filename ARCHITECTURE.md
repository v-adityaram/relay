# Relay architecture

This is the architecture of the first implementation, not the proposed future multi-cloud deployment. Five application processes run independently on a single host. The cloud integrations are optional and have not been verified live.

```mermaid
flowchart TD
  Browser --> Edge[Caddy]
  SDK --> Edge
  Edge --> Gateway
  Edge --> Console
  Console --> Agent
  Agent --> Gateway
  Console --> Redis
  Gateway --> Redis
  Gateway --> Providers[Azure, Gemini, Groq]
  Gateway -. queued events .-> Streams[Redis Streams]
  Streams --> Writer[Trace worker]
  Writer --> SQLite
  Writer -. optional .-> Insights[Application Insights]
  Console --> SQLite
  Redis --> Evaluator
  Evaluator --> Gateway
```

## Request path

Caddy forwards /v1 directly to FastAPI. The console's HTTP proxy serves local development. Authentication hashes a bearer key to find its team. A Redis Lua script atomically enforces per-key rolling RPM. The gateway sanitizes text before cache lookup or upstream invocation. Traces contain metadata only. Topic matching is literal. Chat inputs are restricted to text.

A known deployment or provider is preferred; that preference does not override circuit state or a request-specific outage simulation. Unknown names use price estimates, the last successful latency or manually configured quality scores. An outage header only affects the current request. Five consecutive qualifying upstream failures open a provider for 30 seconds. Redis permits one recovery probe during the probe window. A failed probe reopens the circuit. Successful responses clear the counters. Failure before the first event allows another attempt with jitter or fallback. After content starts, an interrupted stream ends with an error to avoid duplicate tool calls. The agent executes only allowlisted order lookup arguments. Refund issuance requires explicit confirmation and uses SET NX by team and order.

Before each provider attempt another Lua script reserves a conservative input byte estimate plus a completion cap and updates both team and UTC-day currency limits. Monetary units are micro-INR. The actual usage replaces the reservation when returned. Lost usage retains the reservation and marks it estimated. Process failure between reserve and settlement needs operator reconciliation. Rates are static and omit special provider pricing tiers.

## Data model

On a dedicated host, Caddy is the only published service. It terminates HTTPS, forwards streaming requests immediately, marks API responses as non-cacheable and replaces the client address header before forwarding to the private console. Public evaluation team creation has hourly limits per client IP and across the deployment. The Compose project uses dedicated persistent volumes for TLS state, Redis AOF and the SQLite trace database. The demo uses two deterministic providers and does not need cloud model credentials.

| Store | Records |
|---|---|
| Redis with AOF | key digest → team, team → configuration, per-key time windows, per-team spend, daily ceiling, circuit locks, response vectors, prompt lists, active version, eval queue and run history, refund references |
| Redis Streams | events containing a request ID, team, attempts, timing, usage, monetary amount and outcome |
| SQLite WAL | traces(id primary key, team, ts, data), index on team and timestamp |
| Agent process | Two synthetic order definitions. Redis persists approvals and issued references. |

The request handler hands off metadata to a bounded in-process queue without waiting for trace persistence. A publisher forwards to Redis Streams. The trace worker inserts by unique ID, commits and then deletes processed events. A crash before publishing or a full queue can lose traces. Each eval job uses a short-lived team key and distinct system and user messages to bypass semantic caching. A fallback is counted as an evaluation error. Jobs are popped from Redis and need manual requeue after a worker crash.

## Cache and scale

Each team has separate cache keys incorporating model, generation settings and policy. The gateway skips tools, multi-turn conversations, identifiers, redacted data, dynamic terms, schema requests and chaos. Up to 64 entries per bucket are compared by cosine with subject agreement for paraphrases. Exact matches are also accepted. No heuristic prevents every incorrect hit. Disable caching with TTL zero for sensitive routes. Promoted prompts are rendered by the playground, so ordinary API calls remain unmodified.

The first version uses a single host, Redis persistence, SQLite WAL and a static HTML/JS console to reduce service setup. At 10× traffic, measure Redis round trips, embedding CPU, queue depth, upstream quotas and trace write contention. Pipeline Redis state reads, bound the embedding pool, move trace queries to partitioned PostgreSQL and index vectors with pgvector as the corpus grows. Add claim-and-ack jobs, retention and reconciliation before scaling replicas. Separate secret scopes, enforce operator authentication and add an independent backup host before production use. Azure outage tolerance depends on two working non-Azure providers and independent hosting. No cross-region failover or managed PostgreSQL database is deployed. The OpenAI-compatible API is a subset rather than a complete clone of every Chat Completions feature.
