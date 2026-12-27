"""Measure application-level SSE overhead with local Redis and a timed mock upstream."""

import asyncio
import math
import resource
import time
from urllib.parse import urlsplit

import httpx

import gateway as gw
from common import demo, env
from console import Team, team


CONCURRENCY = 50
CHOICE = {"choices": [{"index": 0, "delta": {"content": "OK"}, "finish_reason": None}]}
USAGE = {"choices": [], "usage": {"prompt_tokens": 9, "completion_tokens": 1, "total_tokens": 10}}


class TimedUpstream(httpx.AsyncByteStream):
    def __init__(self, timing):
        self.timing = timing

    async def __aiter__(self):
        started = time.monotonic()
        await asyncio.sleep(0.020)
        self.timing["first_wait"] = time.monotonic() - started
        yield gw.sse(CHOICE).encode()
        started = time.monotonic()
        await asyncio.sleep(0.010)
        self.timing["all_wait"] = self.timing["first_wait"] + time.monotonic() - started
        yield gw.sse(USAGE).encode()
        yield b"data: [DONE]\n\n"


def body(index):
    return dict(model="mock-east", messages=[{"role": "user", "content": str(index)}],
                max_tokens=120, stream=True)


def percentiles(samples):
    ordered = sorted(samples)
    return " ".join(f"p{q}={1000 * ordered[math.ceil(q * len(ordered) / 100) - 1]:.2f}ms"
                    for q in (50, 95, 99))


async def main():
    redis_host = urlsplit(env("REDIS_URL", "redis://localhost:6379")).hostname
    if not demo or redis_host not in {"127.0.0.1", "localhost", "::1"}:
        raise SystemExit("Run with DEMO=1 and dedicated local Redis.")
    key = (await team(Team(ttl=0, rpm=100)))["api_key"]
    waits = {}

    def mock(request):
        import json
        index = int(json.loads(request.content)["messages"][0]["content"])
        waits[index] = {}
        return httpx.Response(200, stream=TimedUpstream(waits[index]))

    success = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(mock)) as upstream:
        gw.providers["mock-east"] = ("https://benchmark.invalid/v1", "fixture", "mock-east-test", 1, 3)
        gw.demo = False
        gw.client = upstream

        async def direct(index):
            start = time.monotonic()
            async with upstream.stream("POST", "https://benchmark.invalid/v1/chat/completions", json=body(index)) as response:
                first = None
                async for chunk in response.aiter_bytes():
                    if first is None:
                        first = time.monotonic() - start
                    success.append((index, chunk.endswith(b"[DONE]\n\n")))
            return first, time.monotonic() - start

        async def relay(index):
            from json import dumps
            start = time.monotonic()
            first = None
            ended = False
            status = None
            payload = dumps(body(index)).encode()
            consumed = False

            async def receive():
                nonlocal consumed
                if not consumed:
                    consumed = True
                    return {"type": "http.request", "body": payload, "more_body": False}
                await asyncio.Future()

            async def send(message):
                nonlocal first, ended, status
                if message["type"] == "http.response.start":
                    status = message["status"]
                chunk = message.get("body", b"")
                if b'"content"' in chunk and first is None:
                    first = time.monotonic() - start
                ended = ended or b"[DONE]" in chunk

            scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
                     "method": "POST", "scheme": "http", "path": "/v1/chat/completions",
                     "query_string": b"", "headers": [(b"authorization", ("Bearer " + key).encode())]}
            await gw.app(scope, receive, send)
            total = time.monotonic() - start
            if status != 200 or not ended or first is None:
                return None
            measured = waits[index]
            return first, total, first - measured["first_wait"], total - measured["all_wait"]

        direct_start = time.process_time()
        baseline = await asyncio.gather(*(direct(i) for i in range(CONCURRENCY)))
        direct_cpu = time.process_time() - direct_start
        assert sum(done for _, done in success) == CONCURRENCY
        start = time.process_time()
        results = await asyncio.gather(*(relay(i) for i in range(CONCURRENCY)))
        cpu = time.process_time() - start
    valid = [result for result in results if result is not None]
    print(f"Gateway SSE completed {len(valid)}/{CONCURRENCY}; errors {CONCURRENCY-len(valid)}")
    assert len(valid) == CONCURRENCY
    for name, values in (
        ("Direct first token", [row[0] for row in baseline]),
        ("Direct end-to-end", [row[1] for row in baseline]),
        ("Gateway first token", [row[0] for row in valid]),
        ("Gateway end-to-end", [row[1] for row in valid]),
        ("Gateway first-token overhead", [row[2] for row in valid]),
        ("Gateway end-to-end overhead", [row[3] for row in valid]),
    ):
        print(name + ": " + percentiles(values))
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    print(f"Direct CPU {direct_cpu:.3f}s; gateway CPU {cpu:.3f}s; process peak RSS {peak:.1f} MiB.")


if __name__ == "__main__":
    asyncio.run(main())
