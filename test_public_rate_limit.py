"""Check public API limits against the dedicated CI Compose stack."""

import subprocess

from test_relay import call, client


def redis(*args):
    return subprocess.check_output(
        ["docker", "compose", "exec", "-T", "redis", "redis-cli", *args], text=True
    ).strip()


def clear_limits():
    keys = redis("--scan", "--pattern", "api-limit:*").splitlines()
    if keys:
        redis("DEL", *keys)


def main():
    clear_limits()
    try:
        for _ in range(24):
            assert client.get("/api/eval/providers").status_code == 200
        assert call({}).status_code == 401
        limited = client.get("/api/eval/providers", headers={"X-Real-IP": "192.0.2.42"})
        assert limited.status_code == 429 and int(limited.headers["retry-after"]) >= 1
        assert client.get("/health").status_code == 200
        assert client.get("/_relay/rate-limit").status_code == 404

        clear_limits()
        redis("EVAL", """
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
for i = 1, 600 do redis.call('ZADD', KEYS[1], now, 'test-' .. i) end
redis.call('EXPIRE', KEYS[1], 61)
return 1
""", "1", "api-limit:all")
        assert client.get("/api/eval/providers").status_code == 429
        print("Public API: 25 per IP, 600 global, spoofed header ignored, HTTP 429 verified.")
    finally:
        clear_limits()


if __name__ == "__main__":
    main()
