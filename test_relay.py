import asyncio
import os
import time

import httpx
from openai import OpenAI

url = os.getenv("BASE", "http://127.0.0.1:8000")
client = httpx.Client(base_url=url, trust_env=False, timeout=60)


def new(**c):
    k = client.post("/api/eval/team", json=c).raise_for_status().json()["api_key"]
    return {"Authorization": "Bearer " + k}


def call(h, msg="What is the refund policy?", **x):
    return client.post(
        "/v1/chat/completions",
        headers=h,
        json=dict(model="auto", messages=[{"role": "user", "content": msg}], **x),
    )


def main():
    assert client.get("/api/info").json()["demo"]
    names = client.get("/api/eval/providers").json()["providers"]
    assert call({}).status_code == 401
    h = new(blocked_topics=["politics"])
    assert call(h, "Politics today").status_code == 403
    assert call(h).json()["usage"]["total_tokens"] == 20
    assert call(h, "Explain your refund rules").json()["usage"]["total_tokens"] == 0
    assert call(new()).json()["usage"]["total_tokens"] == 20
    assert (
        call(h | {"X-Tomato-Chaos": "fail-provider=" + names[0]}).headers[
            "x-relay-provider"
        ]
        == names[1]
    )
    assert call(new(budget_inr=0)).status_code == 429
    assert call(new(tokens=10)).status_code == 429
    one = new(rpm=1)
    assert call(one).status_code == 200 and call(one).status_code == 429
    msg = "मेरा मोबाइल नंबर ९८७६५४३२१० है test@example.org ABCDE1234F 1234 5678 9123"
    answer = call(h, msg).json()["choices"][0]["message"]["content"]
    assert all(i in answer for i in ["[phone]", "[pan]", "[email]", "[aadhaar]"]), (
        answer
    )
    schema = {
        "type": "json_schema",
        "json_schema": {"name": "a", "schema": {"type": "object", "required": ["ok"]}},
    }
    assert call(h, response_format=schema).status_code == 200
    schema["json_schema"]["schema"]["required"] = ["oops"]
    assert call(h, response_format=schema).status_code == 422
    sdk = OpenAI(
        api_key=h["Authorization"][7:],
        base_url=url + "/v1",
        http_client=httpx.Client(trust_env=False),
    )
    for n in names:
        chunks = list(
            sdk.chat.completions.create(
                model=n,
                messages=[dict(role="user", content="order 1042")],
                stream=True,
                stream_options={"include_usage": True},
                tools=[{"type": "function", "function": {"name": "get_order"}}],
            )
        )
        assert chunks[1].choices[0].delta.tool_calls[0].function.name == "get_order"
        assert chunks[-1].usage.total_tokens == 20

    def post(path, **data):
        return (
            client.post("/api/" + path, headers=h, json=data).raise_for_status().json()
        )

    assert post("resolve", order_id="1042")["eligible"]
    assert post("resolve", order_id="1042", confirm=True) == post(
        "resolve", order_id="1042", confirm=True
    )
    assert not post("resolve", order_id="1043")["eligible"]
    post("prompts", text="Check {input}")
    post("promote/3")
    assert call(h).json()["usage"]["total_tokens"] == 20
    post("runs", dataset=[dict(input="eligible", expected="approve")])
    for _ in range(30):
        time.sleep(0.1)
        state = client.get("/api/state", headers=h).json()
        if state["runs"]:
            break
    assert state["active"] == 3 and len(state["runs"][0]["rows"]) == 4
    assert any(x["fallback"] for x in state["traces"])
    assert all(x["accuracy"] == 100 for x in state["runs"][0]["rows"])
    print(
        "contract, SDK, accounting, PII, cache, guardrails, agent, evals, traces passed"
    )


async def load():
    h = new(rpm=150)
    async with httpx.AsyncClient(
        base_url=os.getenv("DIRECT", "http://127.0.0.1:8100"),
        headers=h,
        trust_env=False,
    ) as cl:

        async def once(i):
            start = time.monotonic()
            async with cl.stream(
                "POST",
                "/v1/chat/completions",
                json=dict(
                    model="auto",
                    stream=True,
                    messages=[dict(role="user", content="load " + str(i))],
                ),
            ) as r:
                r.raise_for_status()
                assert (await r.aread()).endswith(b"[DONE]\n\n")
            return (time.monotonic() - start) * 1000

        times = await asyncio.gather(*(once(i) for i in range(50)))
        await asyncio.sleep(0.7)
        rows = client.get("/api/state", headers=h).json()["traces"]
        assert len(rows) == 50, len(rows)
        print("fixture server p95 from trace ms", sorted(x["ms"] for x in rows)[47])
        print("50 concurrent local streams, p95 ms", round(sorted(times)[47], 2))


if __name__ == "__main__":
    main()
    asyncio.run(load())
