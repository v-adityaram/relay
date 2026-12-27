import asyncio
import json
import math
import re

from common import db, demo, digest, encode, groq_alternates, providers


def eligible(body):
    m = body["messages"]
    if (
        len(m) != 1
        or m[0].get("role") != "user"
        or set(body)
        - {
            "messages",
            "model",
            "stream",
            "stream_options",
            "temperature",
            "max_tokens",
            "max_completion_tokens",
        }
    ):
        return False
    s = m[0]["content"]
    return (
        isinstance(s, str)
        and len(s) < 400
        and not re.search(
            r"\d|\[|\b(my|me|i|mine|today|now|status|account|not|never|no|latest|current|tomorrow|yesterday)\b",
            s,
            re.I,
        )
    )


def embed(s):
    if demo:
        s = re.sub("rules", "policy", s.lower())
        words = set(re.findall("[a-z]+", s)) - set(
            "what is the can you explain your a".split()
        )
        indices = {int(digest(w), 16) % 512 for w in words}
        return [int(i in indices) for i in range(512)]

    return next(model().embed([s])).tolist()


from functools import lru_cache


@lru_cache(1)
def model():
    from fastembed import TextEmbedding

    return TextEmbedding("BAAI/bge-small-en-v1.5", threads=1)


async def lookup(t, b, c, preferred, trace):
    s = b["messages"][0]["content"]
    about = {
        k: v for k, v in b.items() if k not in ["messages", "stream", "stream_options"]
    }
    models = [(name, config[2]) for name, config in (providers | groq_alternates).items()]
    version, v = await asyncio.gather(db.get("active:" + t), asyncio.to_thread(embed, s))
    key = "cache:" + t + ":" + digest(encode([about, c, demo, models, preferred, version or "1"]))
    trace["cache_threshold"] = c["threshold"]
    # Require matching policy subject in addition to cosine for paraphrases.
    subjects = lambda x: set(
        re.findall(
            r"\b(refund|delivery|shipping|cancellation|return|exchange|payment|policy|rules|fee|window)\b",
            x.lower().replace("rules", "policy"),
        )
    )
    def intent_words(text):
        filler = set("a an the what is are can could would you your please tell explain me about say".split())
        return set(re.findall(r"[a-z]+", text.lower().replace("rules", "policy"))) - filler

    for item in await db.lrange(key, 0, 63):
        expires, q, w, res = json.loads(item)
        if expires < __import__("time").time():
            continue
        sim = sum(a * z for a, z in zip(v, w)) / max(
            1e-9, math.hypot(*v) * math.hypot(*w)
        )
        if s == q or (
            s.isascii() and q.isascii()
            and subjects(s) - {"policy"}
            and subjects(s) == subjects(q)
            and intent_words(s) == intent_words(q)
            and sim >= c["threshold"]
        ):
            trace["cache_similarity"] = round(sim, 4)
            return None, res
    return (key, s, v), None


async def save(slot, res, ttl):
    import time

    key, q, v = slot
    await (
        db.pipeline()
        .lpush(key, encode([time.time() + ttl, q, v, res]))
        .ltrim(key, 0, 63)
        .expire(key, ttl)
        .execute()
    )
