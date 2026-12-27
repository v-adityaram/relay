"""Exercise live routing with simulated upstreams and real Redis in CI."""

import asyncio
import json

import httpx

import gateway as gw
from common import db, fixture
from console import Team, team


async def main():
    models = ("test-primary", "test-second", "test-third", "test-gemini")
    gw.demo = False
    gw.providers.clear()
    gw.providers.update({
        "groq": ("https://groq.invalid/v1", "fixture", models[0], 1, 3),
        "gemini": ("https://gemini.invalid/v1", "fixture", models[3], 1, 3),
    })
    gw.groq_alternates.update({
        f"groq:{model}": ("https://groq.invalid/v1", "fixture", model, 1, 3)
        for model in models[1:3]
    })
    calls = []
    available = set(models[2:])

    def upstream(request):
        payload = json.loads(request.content)
        model = payload["model"]
        calls.append(model)
        if model not in available:
            return httpx.Response(429, headers={"Retry-After": "60"})
        result = fixture(payload, "gemini")
        result["model"] = model
        return httpx.Response(200, json=result)

    key = (await team(Team(ttl=0)))["api_key"]
    auth = {"Authorization": "Bearer " + key}
    body = {"model": "auto", "messages": [{"role": "user", "content": "Hello"}]}
    keys = ["quota:groq", *("quota:" + name for name in gw.groq_alternates)]
    await db.delete(*keys)
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as mock:
            gw.client = mock
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=gw.app), base_url="http://test"
            ) as relay:
                response = await relay.post("/v1/chat/completions", json=body, headers=auth)
                assert response.raise_for_status().json()["model"] == models[2]
                assert response.headers["X-Relay-Provider"] == "groq"
                assert calls == list(models[:3])
                assert await db.ttl(keys[0]) in range(55, 61)
                calls.clear()
                available.remove(models[2])
                response = await relay.post("/v1/chat/completions", json=body, headers=auth)
                assert response.raise_for_status().json()["model"] == models[3]
                assert calls == list(models[2:])
                assert response.headers["X-Relay-Provider"] == "gemini"
                await db.delete(*keys)
                calls.clear()
                await relay.post(
                    "/v1/chat/completions", json=body,
                    headers=auth | {"X-Tomato-Chaos": "fail-provider=groq"},
                )
                assert calls == [models[3]]
    finally:
        await db.delete(*keys)
    print("Groq routing tests passed: per-model cooldown, Gemini fallback and provider-wide chaos.")


if __name__ == "__main__":
    asyncio.run(main())
