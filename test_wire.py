"""Exercise live adapter transport with intercepted HTTP and real Redis. Only use an isolated test Redis."""

import asyncio
import json

import httpx

import gateway as gw
from common import db, demo, fixture, providers
from console import Team, team


async def main():
    assert demo
    h = {"Authorization": "Bearer " + (await team(Team(ttl=0)))["api_key"]}
    first, second = providers
    await db.delete("open:" + first, "probe:" + first, "fail:" + first, "lock:" + first)
    gw.demo = False
    calls = []
    for n in providers:
        providers[n] = ("https://" + n + ".invalid/v1", "local", n, 1, 3)

    def intercept(req):
        body = json.loads(req.content)
        content = body["messages"][0]["content"]
        assert all(word not in content for word in ("98765", "९८७६५", "example.org", "ABCDE1234F", "5678"))
        assert all(word in content for word in ("[PHONE]", "[EMAIL]", "[PAN]", "[AADHAAR]", "order 1042"))
        name = body["model"]
        calls.append(name)
        if name == first:
            if calls.count(first) == 1:
                return httpx.Response(429)
            if calls.count(first) == 2:
                raise httpx.ReadTimeout("simulated")
            return httpx.Response(503)
        answer = fixture(body, name)
        if body["stream"]:
            data = (
                "".join(gw.sse(c) for c in gw.chunks(answer, True)) + "data: [DONE]\n\n"
            )
            return httpx.Response(200, text=data)
        return httpx.Response(200, json=answer)

    gw.client = httpx.AsyncClient(
        transport=httpx.MockTransport(intercept), trust_env=False
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=gw.app),
        base_url="http://localhost",
        trust_env=False,
    ) as cl:
        for i in range(4):
            res = await cl.post(
                "/v1/chat/completions",
                headers=h,
                json=dict(
                    model=first,
                    stream=True,
                    stream_options=dict(include_usage=True),
                    messages=[dict(role="user", content=(
                        "मेरा मोबाइल नंबर +91 (९८७६५) ४३२१० है. Email test@example.org. "
                        "PAN ABCDE1234F. Aadhaar 1234 5678 9123. Check order 1042."
                    ))],
                ),
            )
            assert (
                res.status_code == 200
                and res.text.endswith("data: [DONE]\n\n")
                and "total_tokens" in res.text
            ), res.text
        assert calls.count(first) == 5 and calls.count(second) == 4, calls
        assert await db.exists("open:" + first)
        await db.delete(
            "open:" + first, "probe:" + first, "fail:" + first, "lock:" + first
        )
    print(
        "HTTP transport simulation passed: redaction, 429, timeout, 503, retries, open circuit, SSE usage"
    )


if __name__ == "__main__":
    asyncio.run(main())
