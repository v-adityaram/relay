import asyncio

import httpx
import jsonschema
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

import cache
from common import (
    HTTPException,
    auth,
    clean,
    db,
    demo,
    encode,
    env,
    fail,
    fixture,
    groq_alternates,
    hooks,
    json,
    providers,
    secrets,
    time,
    vendor,
)

app = FastAPI()
client = httpx.AsyncClient(trust_env=False, timeout=httpx.Timeout(25, connect=4))
outbox = asyncio.Queue(10000)


async def publish():
    while True:
        item = await outbox.get()
        while True:
            try:
                await db.xadd("events", {"trace": encode(item)})
                break
            except Exception:
                await asyncio.sleep(1)


@app.on_event("startup")
async def start():
    app.state.publisher = asyncio.create_task(publish())
    if not demo:
        await asyncio.to_thread(cache.embed, "startup")


@app.exception_handler(HTTPException)
async def error(req, e):
    return JSONResponse(
        {
            "error": {
                "message": e.detail,
                "type": "rate_limit_error" if e.status_code == 429 else "gateway_error",
                "code": str(e.status_code),
            }
        },
        e.status_code,
        headers=e.headers,
    )


reserve = """
if tonumber(redis.call('get',KEYS[2]) or 0)+tonumber(ARGV[1])>tonumber(ARGV[5]) then return 0 end
local money=tonumber(redis.call('hget',KEYS[1],'money') or 0)
local tokens=tonumber(redis.call('hget',KEYS[1],'tokens') or 0)
if money+tonumber(ARGV[1])>tonumber(ARGV[3]) or tokens+tonumber(ARGV[2])>tonumber(ARGV[4]) then return 0 end
redis.call('incrby',KEYS[2],ARGV[1])
redis.call('expire',KEYS[2],172800)
redis.call('hincrby',KEYS[1],'money',ARGV[1])
redis.call('hincrby',KEYS[1],'tokens',ARGV[2])
return 1
"""
rate = """
redis.call('zremrangebyscore',KEYS[1],'-inf',ARGV[1]-60000)
if redis.call('zcard',KEYS[1])>=tonumber(ARGV[2]) then return 0 end
redis.call('zadd',KEYS[1],ARGV[1],ARGV[3])
redis.call('expire',KEYS[1],61)
return 1
"""


def explicit_route(requested):
    routes = providers | groq_alternates
    if requested in providers:
        return requested
    return next((name for name, config in routes.items() if requested in (name, config[2])), None)


async def order(c, b):
    names = list(providers)
    expected_input = len(encode(b["messages"]).encode()) + 16 * len(b["messages"])
    costs = {n: expected_input * providers[n][3] + b["max_tokens"] * providers[n][4] for n in names}
    policy = c["policy"]
    if policy == "fastest":
        observed = await db.hmget("latency", names)
        delays = dict(zip(names, (float(value) if value is not None else 500 for value in observed)))
        names.sort(key=lambda n: (delays[n], costs[n]))
    elif policy == "quality":
        names.sort(key=lambda n: (-c["quality"].get(n, 0), costs[n]))
    else:
        names.sort(key=costs.get)
    preferred = explicit_route(b.get("model"))
    if preferred:
        names.remove(vendor(preferred))
        names.insert(0, vendor(preferred))
    routes = []
    for provider in names:
        group = [provider, *(alias for alias in groq_alternates if vendor(alias) == provider)]
        if preferred in group:
            group.remove(preferred)
            group.insert(0, preferred)
        routes.extend(group)
    return routes


def chunks(res, usage):
    ch = res["choices"][0]
    m = ch["message"].copy()
    if m.get("tool_calls"):
        m["tool_calls"] = [dict(x, index=i) for i, x in enumerate(m["tool_calls"])]
    base = {k: res[k] for k in ["id", "created", "model"]}
    base["object"] = "chat.completion.chunk"
    for delta, reason in [
        ({"role": "assistant"}, None),
        ({k: v for k, v in m.items() if k != "role"}, None),
        ({}, ch["finish_reason"]),
    ]:
        yield dict(base, choices=[dict(index=0, delta=delta, finish_reason=reason)])
    if usage:
        yield dict(base, choices=[], usage=res["usage"])


def sse(x):
    return "data: " + encode(x) + "\n\n"


async def lines(response):
    async for line in response.aiter_lines():
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            return
        if data:
            yield json.loads(data)
    raise IOError("truncated stream")


class Retry(Exception):
    pass


@app.post("/v1/chat/completions")
async def chat(req: Request):
    start = time.monotonic()
    t, k, c = await auth(req)
    tid = secrets.token_hex(12)
    tr = dict(
        id=tid,
        team=t,
        ts=time.time(),
        route=c["policy"],
        provider="—",
        tokens=0,
        money=0,
        hit=False,
        fallback=False,
        status=200,
        attempts=[],
        estimated=False,
        outcome="pending",
        stages={"authentication": "passed"},
        details=[],
    )
    headers = {"X-Relay-Trace": tid}

    def finish(status):
        tr.update(status=status, outcome="success" if status < 400 else "error",
                  ms=round(1000 * (time.monotonic() - start), 2))
        try:
            outbox.put_nowait(tr.copy())
        except asyncio.QueueFull:
            print("trace queue full", flush=True)

    handed = False
    try:
        if not await db.eval(
            rate, 1, "rpm:" + k, int(time.time() * 1000), c["rpm"], tid
        ):
            fail(429, "Key requests per minute exceeded")
        tr["stages"]["rate limit"] = "passed"
        try:
            b = await req.json()
        except ValueError:
            fail(400, "Invalid JSON")
        if (
            not isinstance(b, dict)
            or not isinstance(b.get("messages"), list)
            or not b["messages"]
            or not all(isinstance(x, dict) and "role" in x for x in b["messages"])
        ):
            fail(400, "Expected messages")
        if len(encode(b)) > 64000 or b.get("n", 1) != 1:
            fail(400, "Maximum 64k characters and one choice")
        if not isinstance(b.get("stream_options", {}), dict) or not isinstance(
            b.get("response_format", {}), dict
        ):
            fail(400, "Invalid options")
        if any(
            not isinstance(m.get("content"), (str, type(None))) for m in b["messages"]
        ):
            fail(400, "Text messages only")
        if any(
            k
            not in {
                "model",
                "messages",
                "max_completion_tokens",
                "stream",
                "max_tokens",
                "stream_options",
                "tools",
                "tool_choice",
                "temperature",
                "top_p",
                "n",
                "response_format",
                "stop",
                "parallel_tool_calls",
                "seed",
                "frequency_penalty",
                "presence_penalty",
            }
            for k in b
        ):
            fail(400, "Unsupported option")
        if not isinstance(b.get("model", "auto"), str):
            fail(400, "Model must be a string")
        sanitized = clean(b)
        tr["stages"]["privacy"] = "redacted" if sanitized != b else "checked"
        b = sanitized
        if any(
            word.casefold() in encode(b["messages"]).casefold()
            for word in c["blocked_topics"]
            if word
        ):
            fail(403, "Topic blocked by team policy")
        tr["stages"]["topic policy"] = "passed"
        stream = b.pop("stream", False)
        show = b.pop("stream_options", {}).get("include_usage", False)
        cap = b.pop("max_completion_tokens", b.get("max_tokens", 512))
        if type(cap) != int or not 1 <= cap <= 4096:
            fail(400, "Output cap must be 1–4096")
        b["max_tokens"] = cap
        fmt = b.get("response_format", {})
        if not isinstance(fmt.get("json_schema", {}), dict):
            fail(400, "Invalid schema")
        schema = fmt.get("json_schema", {}).get("schema")
        if schema is not None:
            if '"$ref"' in encode(schema) or '"$dynamicRef"' in encode(schema):
                fail(400, "Use an inline schema")
            try:
                jsonschema.Draft202012Validator.check_schema(schema)
            except jsonschema.SchemaError:
                fail(400, "Invalid JSON schema")
        chaos = req.headers.get("X-Tomato-Chaos", "") if hooks else ""
        slot = None
        route_config = providers | groq_alternates
        routes = await order(c, b)
        requested = b.get("model", "auto")
        explicit = explicit_route(requested)
        tr.update(requested_model=requested if explicit or requested == "auto" else "unrecognized model",
                  selection="explicit" if explicit else "policy",
                  routing_policy=None if explicit else c["policy"],
                  cache_decision="bypassed (chaos)" if chaos else "bypassed",
                  stream=bool(stream))

        def deliver(res):
            if stream:

                async def replay():
                    for x in chunks(res, show):
                        yield sse(x)
                    yield "data: [DONE]\n\n"

                return StreamingResponse(
                    replay(), media_type="text/event-stream", headers=headers
                )
            return JSONResponse(res, headers=headers)

        if routes and not chaos and c["ttl"] and cache.eligible(b):
            tr["cache_decision"] = "miss"
            try:
                slot, hit = await asyncio.wait_for(cache.lookup(t, b, c, routes[0], tr), 2)
            except Exception:
                slot = hit = None
                tr["cache_decision"] = "unavailable"
            if hit:
                tr.update(hit=True, provider="cache", model=hit.get("model"),
                          cache_decision="hit", selection="cache", routing_policy=None)
                headers["X-Relay-Provider"] = "cache"
                hit["usage"] = dict(
                    prompt_tokens=0, completion_tokens=0, total_tokens=0
                )
                hit["id"] = "chatcmpl-" + tid
                return deliver(hit)
        repaired = False
        for index, name in enumerate(routes):
            provider = vendor(name)
            url, key, model, ip, op = route_config[name]
            def record(result):
                tr["details"].append(dict(provider=provider, model=model, outcome=result))
                if result != "sent" and result != "completed" and "fallback_reason" not in tr:
                    tr["fallback_reason"] = result

            if chaos in ("fail-provider=" + name, "fail-provider=" + provider):
                tr["attempts"].append(name + " simulated failure")
                record("simulated outage")
                continue
            if provider == "groq" and await db.exists("quota:" + name):
                tr["attempts"].append(name + " rate limited")
                record("rate-limit cooldown")
                continue
            opened, probing = await db.mget("open:" + name, "probe:" + name)
            if opened:
                record("circuit open")
                continue
            if probing and not await db.set("lock:" + name, 1, nx=True, ex=30):
                record("recovery probe in flight")
                continue
            tr.update(provider=provider, model=model, fallback=bool(index))
            headers["X-Relay-Provider"] = provider
            for attempt in range(3):
                payload = dict(b, model=model, stream=bool(stream and schema is None))
                if payload["stream"]:
                    payload["stream_options"] = {"include_usage": True}
                incoming = len(encode(payload).encode()) + 16 * len(b["messages"])
                amount = incoming * ip + cap * op
                daily = "daily:" + str(int(time.time() / 86400))
                if not await db.eval(
                    reserve,
                    2,
                    "spent:" + t,
                    daily,
                    amount,
                    incoming + cap,
                    round(c["budget_inr"] * 1e6),
                    c["tokens"],
                    int(env("DAILY_MICRO_INR", "25000000")),
                ):
                    fail(429, "Token, team or daily platform budget exhausted")
                tr["stages"]["budget"] = "reserved"
                settled = False

                async def settle(u, unknown=False):
                    nonlocal settled
                    if settled:
                        return
                    settled = True
                    if unknown:
                        tr["estimated"] = True
                        cost, count = amount, incoming + cap
                    else:
                        cost = (
                            u.get("prompt_tokens", 0) * ip
                            + u.get("completion_tokens", 0) * op
                        )
                        count = u.get("total_tokens", 0)
                        for field in ("prompt_tokens", "completion_tokens"):
                            tr[field] = tr.get(field, 0) + u.get(field, 0)
                    tr["money"] += cost
                    tr["tokens"] += count
                    await (
                        db.pipeline()
                        .incrby(daily, cost - amount)
                        .hincrby("spent:" + t, "money", cost - amount)
                        .hincrby("spent:" + t, "tokens", count - incoming - cap)
                        .execute()
                    )

                tick = time.monotonic()

                async def healthy():
                    await (
                        db.pipeline()
                        .delete("fail:" + name, "probe:" + name, "lock:" + name)
                        .hset("latency", name, (time.monotonic() - tick) * 1000)
                        .execute()
                    )

                tr["attempts"].append(name)
                record("sent")
                resp = None
                try:
                    if demo:
                        res = fixture(payload, name)
                    else:
                        if name == "azure":
                            payload["max_completion_tokens"] = payload.pop("max_tokens")
                        request = client.build_request(
                            "POST",
                            url + "/chat/completions",
                            headers={"Authorization": "Bearer " + key},
                            json=payload,
                        )
                        resp = await client.send(request, stream=True)
                        if provider == "groq" and resp.status_code == 429:
                            try:
                                cooldown = max(1, min(86400, int(resp.headers.get("Retry-After", "60"))))
                            except ValueError:
                                cooldown = 60
                            tr["attempts"].append(name + " received HTTP 429")
                            record("HTTP 429")
                            await settle({})
                            await db.set("quota:" + name, 1, ex=cooldown)
                            break
                        if resp.status_code in (408, 429) or resp.status_code >= 500:
                            raise Retry()
                        if resp.status_code >= 400:
                            record("HTTP " + str(resp.status_code))
                            await settle({})
                            if resp.status_code in (401, 403, 404):
                                break
                            fail(400, "Provider rejected request parameters")
                        if payload["stream"]:
                            events = lines(resp)
                            first = await anext(events)

                            async def send():
                                usage = None
                                status = 502
                                try:
                                    usage = first.get("usage")
                                    yield sse(first)
                                    async for part in events:
                                        usage = part.get("usage") or usage
                                        if part.get("choices") or show:
                                            yield sse(part)
                                    status = 200
                                    record("completed")
                                    yield "data: [DONE]\n\n"
                                except Exception:
                                    tr["error"] = "Upstream stream interrupted"
                                    record("stream interrupted")
                                    yield sse(
                                        {
                                            "error": {
                                                "message": "Upstream stream interrupted"
                                            }
                                        }
                                    )
                                finally:

                                    async def close():
                                        try:
                                            await resp.aclose()
                                            await settle(usage, not usage)
                                            if status == 200:
                                                await healthy()
                                        finally:
                                            finish(status)

                                    await asyncio.shield(close())

                            handed = True
                            return StreamingResponse(
                                send(), media_type="text/event-stream", headers=headers
                            )
                        res = json.loads(await resp.aread())
                    await settle(res.get("usage"), not res.get("usage"))
                    if not res.get("choices"):
                        raise Retry()
                    if schema is not None:
                        try:
                            jsonschema.validate(
                                json.loads(res["choices"][0]["message"]["content"]),
                                schema,
                            )
                        except (ValueError, TypeError, jsonschema.ValidationError):
                            if repaired:
                                fail(422, "Output invalid after one repair")
                            repaired = True
                            tr["repair"] = True
                            b["messages"] += [
                                clean(res["choices"][0]["message"]),
                                dict(
                                    role="user",
                                    content="Repair the previous JSON to match the requested schema. Output only valid JSON.",
                                ),
                            ]
                            continue
                    await healthy()
                    record("completed")
                    if (
                        slot
                        and name == routes[0]
                        and res["choices"][0]["finish_reason"] == "stop"
                        and clean(res) == res
                    ):
                        try:
                            await cache.save(slot, res, c["ttl"])
                        except Exception:
                            tr["cache_write"] = "unavailable"
                    return deliver(res)
                except (
                    Retry,
                    httpx.HTTPError,
                    IOError,
                    ValueError,
                    StopAsyncIteration,
                ) as exc:
                    record("timeout" if isinstance(exc, httpx.TimeoutException) else
                           "HTTP " + str(resp.status_code) if resp is not None and resp.status_code >= 400 else "upstream error")
                    await settle({}, resp is None or resp.status_code == 200)
                    if await db.incr("fail:" + name) >= 5 or await db.exists(
                        "probe:" + name
                    ):
                        await (
                            db.pipeline()
                            .set("open:" + name, 1, ex=30)
                            .set("probe:" + name, 1, ex=300)
                            .execute()
                        )
                        break
                    if attempt >= 1:
                        break
                    await asyncio.sleep(0.08 * (2 ** attempt) + secrets.randbelow(80) / 1000)
                finally:
                    if resp is not None and not handed:
                        await resp.aclose()
        fail(503, "No healthy provider")
    except HTTPException as e:
        tr.update(status=e.status_code, error=e.detail)
        e.headers = {**(e.headers or {}), "X-Relay-Trace": tid}
        raise
    except Exception:
        tr["status"] = 500
        raise
    finally:
        if not handed:
            finish(tr["status"])
