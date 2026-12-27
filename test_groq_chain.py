"""Exercise live routing with simulated upstreams and real Redis in CI."""

import asyncio
import json
from unittest.mock import AsyncMock, patch

import httpx

import gateway as gw
from common import db, fixture
from console import Team, team


async def test_policies():
    from common import providers as configured_providers

    groq, gemini = "openai/gpt-oss-120b", "gemini-3.5-flash-lite"
    alternate = "groq:openai/gpt-oss-20b"
    routes = {
        "groq": ("https://groq.invalid/v1", "fixture", groq, 33, 71),
        "gemini": ("https://gemini.invalid/v1", "fixture", gemini, 30, 250),
    }
    aliases = {alternate: ("https://groq.invalid/v1", "fixture", alternate.split(":")[1], 17, 36)}
    cfg = {"policy": "quality", "quality": {"gemini": 100, "groq": 0}}
    body = {"model": "auto", "messages": [{"role": "user", "content": "Hello"}], "max_tokens": 512}
    with patch.dict(configured_providers, routes, clear=True), patch.dict(gw.groq_alternates, aliases, clear=True):
        assert await gw.order(cfg, body) == ["gemini", "groq", alternate]
        assert await gw.order(cfg, body | {"model": "unknown-name"}) == ["gemini", "groq", alternate]
        assert await gw.order(cfg, body | {"model": groq}) == ["groq", alternate, "gemini"]
        assert await gw.order(cfg, body | {"model": "openai/gpt-oss-20b"}) == [alternate, "groq", "gemini"]
        assert await gw.order(cfg | {"policy": "cheapest"}, body) == ["groq", alternate, "gemini"]
        expensive_input = body | {"messages": [{"role": "user", "content": "a" * 50000}], "max_tokens": 5}
        assert await gw.order(cfg | {"policy": "cheapest"}, expensive_input) == ["gemini", "groq", alternate]
        with patch.object(gw.db, "hmget", AsyncMock(return_value=["900", "220"])):
            assert await gw.order(cfg | {"policy": "fastest"}, body) == ["gemini", "groq", alternate]
        with patch.object(gw.db, "hmget", AsyncMock(return_value=[None, "220"])):
            assert await gw.order(cfg | {"policy": "fastest"}, body) == ["gemini", "groq", alternate]
    print("Policy tests passed: pricing, observed latency, cold starts, quality, unknown models and explicit Groq aliases.")


async def main():
    await test_policies()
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
                await db.delete(*keys)
                available.add(models[2])
                await db.set("open:gemini", 1, ex=30)
                await db.set("probe:gemini", 1, ex=300)
                try:
                    calls.clear()
                    request = body | {"model": "gemini"}
                    response = await relay.post("/v1/chat/completions", json=request, headers=auth)
                    assert response.raise_for_status().headers["X-Relay-Provider"] == "groq"
                    assert models[3] not in calls
                    await db.delete("open:gemini")
                    calls.clear()
                    response = await relay.post("/v1/chat/completions", json=request, headers=auth)
                    assert response.raise_for_status().headers["X-Relay-Provider"] == "gemini"
                    assert calls == [models[3]]
                    assert not await db.exists("probe:gemini", "lock:gemini")
                    await db.delete(*keys)
                    available.clear()
                    response = await relay.post("/v1/chat/completions", json=body, headers=auth)
                    assert response.status_code == 503 and response.headers.get("X-Relay-Trace")
                finally:
                    await db.delete("open:gemini", "probe:gemini", "lock:gemini")
    finally:
        await db.delete(*keys)
    print("Groq routing tests passed: per-model cooldown, Gemini fallback and provider-wide chaos.")


if __name__ == "__main__":
    asyncio.run(main())
