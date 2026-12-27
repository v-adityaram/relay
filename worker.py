import asyncio
import sqlite3
import statistics

import httpx

from common import clean, db, digest, encode, env, gateway, json, providers, secrets, time


async def traces():
    telemetry = None
    if env("APPLICATIONINSIGHTS_CONNECTION_STRING"):
        import logging

        from azure.monitor.opentelemetry import configure_azure_monitor

        configure_azure_monitor(logger_name="relay.traces")
        telemetry = logging.getLogger("relay.traces")
        telemetry.setLevel(logging.INFO)
    sql = sqlite3.connect(env("TRACE_DB", "traces.db"))
    sql.executescript(
        "pragma journal_mode=WAL;create table if not exists traces(id text primary key,team text,ts real,data text);create index if not exists by_team on traces(team,ts)"
    )
    while True:
        for _, events in await db.xread({"events": "0-0"}, count=100, block=2000):
            for _, event in events:
                x = json.loads(event["trace"])
                if telemetry:
                    telemetry.info(
                        "relay.request",
                        extra={k: v for k, v in x.items() if k != "attempts"},
                    )
                sql.execute(
                    "insert or ignore into traces values(?,?,?,?)",
                    (x["id"], x["team"], x["ts"], event["trace"]),
                )
            sql.commit()
            await db.xdel("events", *[i for i, _ in events])


async def evaluate(t, run):
    key = secrets.token_urlsafe(32)
    await db.set("key:" + digest(key), t, ex=900)
    prompts = await db.lrange("prompts:" + t, 0, -1)
    rows = []
    async with httpx.AsyncClient(trust_env=False, timeout=40) as cl:
        for v in run["versions"]:
            for n in list(providers)[:2]:
                good = errors = money = 0
                times = []
                cases = []
                for ex in run["dataset"]:
                    start = time.monotonic()
                    case = {"expected": ex["expected"], "actual": None, "outcome": "provider error"}
                    try:
                        msg = prompts[v - 1].replace("{input}", ex["input"])
                        res = await cl.post(
                            gateway + "/v1/chat/completions",
                            headers={"Authorization": "Bearer " + key},
                            json=dict(
                                model=n,
                                messages=[
                                    dict(role="system", content="Evaluate this case."),
                                    dict(role="user", content=msg),
                                ],
                                max_tokens=384,
                            ),
                        )
                        res.raise_for_status()
                        body = res.json()
                        u = body["usage"]
                        if (
                            body["model"] != providers[n][2]
                            or res.headers.get("x-relay-provider") != n
                        ):
                            raise ValueError("fallback")
                        money += (
                            u["prompt_tokens"] * providers[n][3]
                            + u["completion_tokens"] * providers[n][4]
                        )
                        choice = body["choices"][0]
                        actual = choice["message"].get("content")
                        expected = ex["expected"].strip().casefold()
                        answer = actual.strip().casefold() if isinstance(actual, str) else ""
                        case["trace"] = res.headers.get("x-relay-trace")
                        case["actual"] = clean(actual)[:500] if isinstance(actual, str) else None
                        if choice.get("finish_reason") == "length":
                            case["outcome"] = "truncated"
                        elif not answer or (expected in {"approve", "deny"} and answer not in {"approve", "deny"}):
                            case["outcome"] = "invalid output"
                        else:
                            case["outcome"] = "correct" if answer == expected else "wrong answer"
                            good += int(answer == expected)
                    except Exception:
                        errors += 1
                    times.append(1000 * (time.monotonic() - start))
                    cases.append(case)
                rows.append(
                    dict(
                        version=v,
                        provider=n,
                        model=providers[n][2],
                        accuracy=round(good * 100 / len(times)),
                        ms=round(statistics.mean(times), 2),
                        money=money,
                        errors=errors,
                        cases=cases,
                        completed=sum(case["outcome"] in {"correct", "wrong answer"} for case in cases),
                        invalid=sum(case["outcome"] == "invalid output" for case in cases),
                        truncated=sum(case["outcome"] == "truncated" for case in cases),
                    )
                )
    await db.lpush("runs:" + t, encode(dict(ts=time.time(), rows=rows, **run)))
    await db.delete("key:" + digest(key))


async def jobs():
    while True:
        _, raw = await db.blpop("jobs")
        job = json.loads(raw)
        try:
            await evaluate(job["team"], job["run"])
        finally:
            await db.delete("running:" + job["team"])


asyncio.run(traces() if __import__("sys").argv[1] == "trace" else jobs())
