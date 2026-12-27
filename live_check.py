"""Small paid-provider smoke test. Only run against your own live instance."""

import os
import httpx
import json

base = os.environ["RELAY_URL"].rstrip("/")
with httpx.Client(base_url=base, timeout=90) as cl:
    assert not cl.get("/api/info").raise_for_status().json()["demo"]
    providers = cl.get("/api/eval/providers").raise_for_status().json()["providers"]
    assert len(providers) >= 2
    key = (
        cl.post("/api/eval/team", json={"rpm": 12}).raise_for_status().json()["api_key"]
    )
    headers = {"Authorization": "Bearer " + key}
    path = "/v1/chat/completions"
    for name in providers:
        request = {
            "model": name,
            "messages": [
                {"role": "user", "content": "Call get_order with order_id 1042"}
            ],
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": "get_order",
                        "parameters": {
                            "type": "object",
                            "properties": {"order_id": {"type": "string"}},
                            "required": ["order_id"],
                        },
                    },
                }
            ],
            "tool_choice": "required",
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        with cl.stream("POST", path, json=request, headers=headers) as r:
            r.raise_for_status()
            assert r.headers["x-relay-provider"] == name
            events = [line[6:] for line in r.iter_lines() if line.startswith("data: ")]
            assert events[-1] == "[DONE]"
            chunks = [json.loads(line) for line in events[:-1]]
            assert any(
                x.get("usage", {}).get("total_tokens") for x in chunks if x.get("usage")
            )
            assert any(
                c["delta"].get("tool_calls") for x in chunks for c in x["choices"]
            )
        print(name, "streaming tools passed")
    r = cl.post(
        path,
        headers={**headers, "X-Tomato-Chaos": "fail-provider=" + providers[0]},
        json={"model": "auto", "messages": [{"role": "user", "content": "Say hello"}]},
    ).raise_for_status()
    assert r.headers["x-relay-provider"] != providers[0]
    print("Chaos passed")
