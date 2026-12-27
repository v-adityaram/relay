import asyncio
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, time as day_time
from ipaddress import ip_address

import httpx
from fastapi import Depends, FastAPI, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field
from redis.exceptions import RedisError

from common import (
    auth,
    clean,
    db,
    demo,
    digest,
    encode,
    env,
    fail,
    gateway,
    hooks,
    json,
    providers,
    secrets,
    time,
    token,
)

app = FastAPI()

TEAM_CREATION_LIMIT = """
if tonumber(redis.call('GET', KEYS[1]) or '0') >= 60
   or tonumber(redis.call('GET', KEYS[2]) or '0') >= 600 then
    return 0
end
for _, key in ipairs(KEYS) do
    if redis.call('INCR', key) == 1 then
        redis.call('EXPIRE', key, 7200)
    end
end
return 1
"""

PUBLIC_API_LIMIT = """
local clock = redis.call('TIME')
local now = tonumber(clock[1]) * 1000 + math.floor(tonumber(clock[2]) / 1000)
local cutoff = now - 60000
for i, key in ipairs(KEYS) do
    redis.call('ZREMRANGEBYSCORE', key, '-inf', cutoff)
    local limit = i == 1 and 600 or 25
    if redis.call('ZCARD', key) >= limit then
        local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
        return math.max(1, math.ceil((tonumber(oldest[2]) + 60000 - now) / 1000))
    end
end
for _, key in ipairs(KEYS) do
    redis.call('ZADD', key, now, ARGV[1])
    redis.call('EXPIRE', key, 61)
end
return 0
"""


class Team(BaseModel):
    rpm: int = Field(60, ge=0, le=500)
    budget_inr: float = Field(10, ge=0, le=10000)
    tokens: int = Field(200000, ge=0, le=10000000)
    blocked_topics: list[str] = []
    policy: str = Field("cheapest", pattern="^(cheapest|fastest|quality)$")
    threshold: float = Field(0.93, ge=0.8, le=1)
    ttl: int = Field(600, ge=0, le=86400)
    quality: dict[str, float] = {}


class Prompt(BaseModel):
    text: str = Field(min_length=1, max_length=2000)


class Example(BaseModel):
    input: str = Field(max_length=500)
    expected: str = Field(min_length=1, max_length=200)


class Run(BaseModel):
    dataset: list[Example] = Field(min_length=1, max_length=10)
    versions: list[int] = Field(default=[1, 2], min_length=2, max_length=2)


class Order(BaseModel):
    order_id: str = Field(pattern="^[0-9]{4}$")
    confirm: bool = False


async def guard(req: Request):
    if not hooks:
        fail(404, "Disabled")
    addr = req.client.host
    if env("TRUST_RELAY_EDGE") == "1":
        # Compose keeps the console private and Caddy replaces this header.
        try:
            addr = ip_address(req.headers.get("x-real-ip", addr)).compressed
        except ValueError:
            pass
    hour = str(int(time.time() / 3600))
    key = f"hook:{hour}:{digest(addr)}"
    shared = f"hook:{hour}:all"
    if not await db.eval(TEAM_CREATION_LIMIT, 2, key, shared):
        fail(429, "Sandbox creation limit")


async def issue(t):
    key = "relay_" + secrets.token_urlsafe(24)
    await db.set("key:" + digest(key), t)
    return {"api_key": key}


@app.post("/api/eval/team", dependencies=[Depends(guard)])
async def team(cfg: Team = Team()):
    t = secrets.token_hex(6)
    await db.set("cfg:" + t, cfg.model_dump_json())
    await db.rpush(
        "prompts:" + t,
        "Decide approve or deny for this refund. {input}",
        "Return only approve for eligible refunds or deny for ineligible ones. No explanation. {input}",
    )
    return await issue(t)


@app.get("/api/eval/providers")
async def names():
    if not hooks:
        fail(404, "Disabled")
    return {"providers": list(providers)}


@app.get("/api/info")
async def info():
    return dict(demo=demo, hooks=hooks, models={n: p[2] for n, p in providers.items()})


@app.get("/")
async def index():
    return FileResponse("index.html")


@app.get("/_relay/rate-limit", include_in_schema=False)
async def limit_public_api(req: Request):
    """Called by the private Caddy authorization handler before forwarding."""
    if env("TRUST_RELAY_EDGE") != "1":
        fail(404, "Not found")
    try:
        ip = ip_address(req.headers.get("x-real-ip", "")).compressed
    except ValueError:
        fail(400, "Invalid client address")
    try:
        wait = await asyncio.wait_for(
            db.eval(PUBLIC_API_LIMIT, 2, "api-limit:all", "api-limit:ip:" + digest(ip), secrets.token_hex(12)),
            timeout=2,
        )
    except (OSError, RedisError):
        return Response(status_code=503, headers={"Retry-After": "5", "Cache-Control": "no-store"})
    if wait:
        return Response(
            content=encode({"error": "Too many requests. Try again in a moment."}),
            status_code=429,
            media_type="application/json",
            headers={"Retry-After": str(wait), "Cache-Control": "no-store"},
        )
    return Response(status_code=204)


@app.get("/health")
async def health():
    try:
        await asyncio.wait_for(db.ping(), timeout=2)
        with closing(sqlite3.connect(env("TRACE_DB", "traces.db"), timeout=1)) as sql:
            sql.execute("select id from traces limit 1").fetchone()
    except (sqlite3.Error, OSError, RedisError):
        fail(503, "Storage unavailable")
    return {"status": "ok", "demo": demo}


@app.post("/api/settings")
async def settings(cfg: Team, a=Depends(auth)):
    t, _, old = a
    # Team keys only allow tightening their original spending ceilings.
    if any(getattr(cfg, k) > old[k] for k in ["rpm", "budget_inr", "tokens"]):
        fail(403, "Create another sandbox to increase limits")
    await db.set("cfg:" + t, cfg.model_dump_json())
    return cfg


@app.post("/api/rotate")
async def rotate(a=Depends(auth)):
    t, k, _ = a
    await db.delete("key:" + k)
    return await issue(t)


@app.get("/api/state")
async def state(a=Depends(auth)):
    t, k, c = a
    sql = sqlite3.connect(env("TRACE_DB", "traces.db"))
    sql.execute(
        "create table if not exists traces(id text primary key,team text,ts real,data text)"
    )
    rows = [
        json.loads(x[0])
        for x in sql.execute(
            "select data from traces where team=? order by ts desc limit 200", (t,)
        )
    ]
    sql.close()
    result = (
        await db.pipeline()
        .hgetall("spent:" + t)
        .lrange("prompts:" + t, 0, -1)
        .get("active:" + t)
        .lrange("runs:" + t, 0, 9)
        .lrange("orders:" + t, 0, 9)
        .execute()
    )
    return dict(
        team=t,
        config=c,
        traces=rows,
        spent=result[0],
        prompts=result[1],
        active=int(result[2] or 1),
        runs=[json.loads(x) for x in result[3]],
        orders=[json.loads(x) for x in result[4]],
        circuits={n: bool(await db.exists("open:" + n)) for n in providers},
    )


@app.post("/api/prompts")
async def add(p: Prompt, a=Depends(auth)):
    if "{input}" not in p.text:
        fail(400, "Include {input}")
    return await db.rpush("prompts:" + a[0], clean(p.text))


@app.post("/api/promote/{v}")
async def promote(v: int, a=Depends(auth)):
    if v < 1 or v > await db.llen("prompts:" + a[0]):
        fail(400, "Unknown version")
    await db.set("active:" + a[0], v)
    return v


@app.post("/api/runs")
async def run(r: Run, a=Depends(auth)):
    t, k, c = a
    if (
        min(r.versions) < 1
        or max(r.versions) > await db.llen("prompts:" + t)
        or len(set(r.versions)) < 2
    ):
        fail(400, "Select two different versions")
    if not await db.set("running:" + t, 1, nx=True, ex=900):
        fail(429, "Run already queued")
    await db.rpush("jobs", encode(dict(team=t, run=clean(r.model_dump()))))
    return {"queued": True}


@app.post("/api/resolve")
async def resolve(o: Order, req: Request, a=Depends(auth)):
    t = a[0]
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=65) as cl:
            res = await cl.post(
                env("AGENT", "http://localhost:8200") + "/resolve",
                headers={"Authorization": "Bearer " + token(req)},
                json=o.model_dump(),
            )
    except httpx.TimeoutException:
        fail(504, "The refund check timed out. Try checking eligibility again.")
    except httpx.HTTPError:
        fail(502, "The refund agent is temporarily unavailable.")
    if res.status_code != 200:
        safe_errors = {
            401: "Reconnect with a valid team key.",
            403: "This request was blocked by team policy or the order needs an eligible check before confirmation.",
            404: "The sample order does not exist.",
            429: "A team limit or provider quota was reached. Check Team settings and try again later.",
        }
        fail(res.status_code, safe_errors.get(res.status_code, "The refund agent could not complete this request."))
    data = res.json()
    await db.lpush("orders:" + t, encode(data))
    return data


# Single origin for local development. Caddy routes /v1 directly in production.
from fastapi.responses import StreamingResponse

upstream = httpx.AsyncClient(trust_env=False, timeout=90)


@app.post("/v1/chat/completions")
async def proxy(req: Request):
    r = await upstream.send(
        upstream.build_request(
            "POST",
            gateway + "/v1/chat/completions",
            content=await req.body(),
            headers={
                k: v
                for k, v in req.headers.items()
                if k in ("authorization", "content-type", "x-tomato-chaos")
            },
        ),
        stream=True,
    )

    async def forward():
        try:
            async for part in r.aiter_bytes():
                yield part
        finally:
            await r.aclose()

    return StreamingResponse(
        forward(),
        status_code=r.status_code,
        headers={
            k: v
            for k, v in r.headers.items()
            if k.startswith("x-relay") or k == "content-type"
        } | {"Cache-Control": "no-store"},
    )


@app.get("/api/admin/spend")
async def spend(req: Request, day: date | None = None):
    secret = env("ADMIN_KEY", "")
    if not secret or not secrets.compare_digest(digest(token(req)), digest(secret)):
        fail(403, "Admin key required")
    if day is not None:
        start = datetime.combine(day, day_time.min, tzinfo=UTC).timestamp()

        def recorded_spend():
            with closing(sqlite3.connect(env("TRACE_DB", "traces.db"), timeout=2)) as sql:
                return [
                    {"team": team, "inr": money / 1e6, "tokens": count}
                    for team, money, count in sql.execute(
                        """SELECT team, COALESCE(SUM(json_extract(data, '$.money')), 0),
                               COALESCE(SUM(json_extract(data, '$.tokens')), 0)
                           FROM traces WHERE ts >= ? AND ts < ?
                           GROUP BY team ORDER BY 2 DESC, team LIMIT 100""",
                        (start, start + 86400),
                    )
                ]

        return {"day": day.isoformat(), "timezone": "UTC", "basis": "recorded trace estimates",
                "teams": await asyncio.to_thread(recorded_spend)}
    rows = []
    async for k in db.scan_iter("spent:*"):
        data = await db.hgetall(k)
        rows.append(
            {
                "team": k.split(":")[1],
                "inr": int(data["money"]) / 1e6,
                "tokens": int(data["tokens"]),
            }
        )
    return sorted(rows, key=lambda x: -x["inr"])
