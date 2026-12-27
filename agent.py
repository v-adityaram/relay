import httpx
from fastapi import Depends, FastAPI, Request

from common import auth, clean, db, encode, fail, gateway, json, secrets, token

app = FastAPI()
orders = {
    "1042": {"item": "Paneer bowl", "amount": 349, "eligible": True},
    "1043": {"item": "Masala dosa", "amount": 179, "eligible": False},
}
tools = [
    dict(
        type="function",
        function=dict(
            name="get_order",
            description="Look up the specified order",
            parameters=dict(
                type="object",
                properties=dict(order_id=dict(type="string")),
                required=["order_id"],
            ),
        ),
    )
]


@app.post("/resolve")
async def resolve(req: Request, a=Depends(auth)):
    t = a[0]
    b = await req.json()
    oid = b["order_id"]
    if oid not in orders:
        fail(404, "Unknown order")
    order = orders[oid]
    ref = "refund:" + t + ":" + oid
    if b["confirm"]:
        issued = await db.get(ref)
        if not order["eligible"] or (
            not issued and not await db.exists("ready:" + ref)
        ):
            fail(403, "Check eligibility first")
        if not issued:
            await db.set(ref, "RF-" + secrets.token_hex(4), nx=True)
            issued = await db.get(ref)
        return dict(
            order=oid,
            answer="Mock refund ₹" + str(order["amount"]) + " · " + issued,
            steps=["initiate_refund"],
        )
    async with httpx.AsyncClient(trust_env=False, timeout=30) as cl:
        messages = [
            dict(
                role="system",
                content="Use get_order. Report eligibility only. Never claim payment was issued.",
            ),
            dict(role="user", content="Check refund for order " + oid),
        ]
        ids = []

        async def ask(**extra):
            r = await cl.post(
                gateway + "/v1/chat/completions",
                headers={"Authorization": "Bearer " + token(req)},
                json=dict(messages=messages, model="auto", **extra),
            )
            if r.status_code != 200:
                messages_by_status = {
                    401: "Reconnect with a valid team key.",
                    403: "The team policy blocked this refund check.",
                    429: "A team limit or provider quota was reached. Check Team settings and try again later.",
                }
                fail(r.status_code, messages_by_status.get(r.status_code, "The gateway could not complete the refund check."))
            ids.append(r.headers["x-relay-trace"])
            return r.json()["choices"][0]["message"]

        m = await ask(tools=tools, tool_choice="required")
        calls = m.get("tool_calls") or []
        if len(calls) != 1:
            fail(502, "Expected one lookup")
        call = calls[0]
        try:
            f = call["function"]
            valid = f["name"] == "get_order" and str(json.loads(f["arguments"]).get("order_id")) == oid and bool(call["id"])
        except (ValueError, KeyError, TypeError, AttributeError):
            valid = False
        if not valid:
            fail(502, "Invalid lookup")
        messages.extend(
            [m, dict(role="tool", tool_call_id=call["id"], content=encode(order))]
        )
        answer = await ask(tools=tools, tool_choice="none")
        content = answer.get("content")
        if not isinstance(content, str) or not content.strip():
            content = "This order is eligible for a mock refund." if order["eligible"] else "This order is not eligible for a mock refund."
        if order["eligible"]:
            await db.set("ready:" + ref, 1, ex=300)
        return dict(
            order=oid,
            answer=clean(content),
            eligible=order["eligible"],
            steps=["get_order", "check_refund_eligibility"],
            traces=ids,
        )
