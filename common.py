import hashlib
import json
import os
import re
import secrets
import time
import unicodedata

import redis.asyncio as redis
from dotenv import load_dotenv
from fastapi import HTTPException, Request

load_dotenv()
env = os.getenv
db = redis.from_url(
    env("REDIS_URL", "redis://localhost:6379"),
    decode_responses=True,
    socket_timeout=None,
)
demo = env("DEMO", "1") == "1"
hooks = env("EVAL_HOOKS", "0") == "1"
gateway = env("GATEWAY", "http://localhost:8100")


def digest(x):
    return hashlib.sha256(x.encode()).hexdigest()


def encode(x):
    return json.dumps(x, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def fail(code, msg):
    raise HTTPException(code, msg)


def token(req):
    return (
        req.headers.get("authorization", "").removeprefix("Bearer ").strip()
        if req.headers.get("authorization", "").startswith("Bearer ")
        else ""
    )


async def auth(req: Request):
    k = digest(token(req))
    t = await db.get("key:" + k)
    if not t:
        fail(401, "Invalid team key")
    return t, k, json.loads(await db.get("cfg:" + t))


providers = {}
gemini_proxy_token = env("GEMINI_PROXY_TOKEN", "")
for name, url in [
    ("azure", env("AZURE_URL", "")),
    ("gemini", "https://ask.vaditya.in/internal/relay-gemini" if gemini_proxy_token
     else "https://generativelanguage.googleapis.com/v1beta/openai"),
    ("groq", "https://api.groq.com/openai/v1"),
]:
    p = name.upper()
    credential = gemini_proxy_token if name == "gemini" and gemini_proxy_token else env(p + "_KEY")
    if not demo and credential and env(p + "_MODEL") and url:
        providers[name] = (
            url.rstrip("/"),
            credential,
            env(p + "_MODEL"),
            int(os.environ[p + "_INPUT"]),
            int(os.environ[p + "_OUTPUT"]),
        )
if demo:
    providers = {
        n: ("", "", n + "-test", i, i * 3)
        for i, n in enumerate(["mock-east", "mock-west"], 1)
    }
if len(providers) < 2:
    raise RuntimeError(
        "Configure two independent providers, deployment names and micro-INR prices"
    )

# Additional model routes reuse the Groq key, but keep separate limits and costs.
groq_alternates = {}
if not demo and "groq" in providers:
    url, key, primary, _, _ = providers["groq"]
    alternates = json.loads(env("GROQ_FALLBACK_MODELS", "[]"))
    if not isinstance(alternates, list) or len(alternates) > 4:
        raise RuntimeError("GROQ_FALLBACK_MODELS must be a list of at most four models")
    for item in alternates:
        model = item["model"]
        rates = item["input"], item["output"]
        route = "groq:" + model
        if model == primary or route in groq_alternates or any(
            type(rate) is not int or rate < 0 for rate in rates
        ):
            raise RuntimeError("Groq fallback models need unique IDs and nonnegative integer prices")
        groq_alternates[route] = (url, key, model, *rates)


def vendor(route):
    return route.split(":", 1)[0]
patterns = [
    ("EMAIL", r"[\w.+-]+@[\w.-]+\.\w+"),
    ("PAN", r"\b[A-Z]{5}\d{4}[A-Z]\b"),
    ("PHONE", r"(?<!\d)(?:(?:\+?91|0)[ -.()]*)?[6-9](?:[ -.()]*\d){9}(?!\d)"),
    ("AADHAAR", r"(?<!\d)\d{4}[ -]?\d{4}[ -]?\d{4}(?!\d)"),
    ("PHONE", r"(?<!\d)(?:\+?\d[ ().-]*){9,14}\d(?!\d)"),
]
patterns[2], patterns[3] = patterns[3], patterns[2]


def clean(x):
    if isinstance(x, list):
        return [clean(i) for i in x]
    if isinstance(x, dict):
        return {k: clean(v) for k, v in x.items()}
    if not isinstance(x, str):
        return x
    x = "".join(str(unicodedata.decimal(c)) if c.isdecimal() else c for c in x)
    for key, pat in patterns:
        x = re.sub(pat, "[" + key + "]", x, flags=re.I)
    return x


def fixture(body, name):
    msg = body["messages"]
    s = str(msg[-1].get("content", "")).lower()
    text = "Test reply · " + s
    if "eligible" in s:
        text = "approve" if "ineligible" not in s.split(".")[-1] else "deny"
    m = {"role": "assistant", "content": text}
    if body.get("tools") and msg[-1]["role"] != "tool":
        f = body["tools"][0]["function"]
        args = (
            {"order_id": next(iter(re.findall(r"\d+", s)), "1042")}
            if f["name"] == "get_order"
            else {}
        )
        m.update(
            content=None,
            tool_calls=[
                dict(
                    id="call_demo",
                    type="function",
                    function=dict(name=f["name"], arguments=encode(args)),
                )
            ],
        )
    elif msg[-1]["role"] == "tool":
        order = json.loads(s)
        m["content"] = (
            "Refund eligible. Confirm to issue."
            if order.get("eligible")
            else "Order is ineligible for refund."
        )
    if body.get("response_format"):
        m["content"] = '{"ok":true}' if "repair" in s else "invalid"
    return dict(
        id="chatcmpl-" + secrets.token_hex(6),
        created=int(time.time()),
        object="chat.completion",
        model=providers[name][2],
        choices=[
            dict(
                index=0,
                message=m,
                finish_reason="tool_calls" if m.get("tool_calls") else "stop",
            )
        ],
        usage=dict(prompt_tokens=12, completion_tokens=8, total_tokens=20),
    )
