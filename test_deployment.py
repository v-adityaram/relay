"""Smoke-check a dedicated demo Compose project. Restarts its containers."""

import subprocess
import time

import httpx

from test_relay import call, client, new


def ready():
    for _ in range(60):
        try:
            response = client.get("/health", timeout=3)
            if response.status_code == 200:
                assert response.json() == {"status": "ok", "demo": True}
                return
        except httpx.TransportError:
            pass
        time.sleep(0.5)
    raise AssertionError("Relay did not become healthy")


def main():
    ready()
    dashboard = client.get("/")
    assert dashboard.status_code == 200 and "Relay" in dashboard.text
    response = client.get("/api/eval/providers")
    assert response.status_code == 200
    assert response.json()["providers"] == ["mock-east", "mock-west"]
    headers = new(rpm=30, budget_inr=5, blocked_topics=["politics"])
    first = call(headers)
    second = call(headers)
    assert first.status_code == second.status_code == 200
    assert first.json()["usage"]["total_tokens"] > 0
    assert second.json()["usage"]["total_tokens"] == 0
    assert "no-store" in first.headers.get("cache-control", "")
    assert call(headers, "politics").status_code == 403
    assert call(new(budget_inr=0)).status_code == 429
    limited = new(rpm=1)
    assert call(limited).status_code == 200 and call(limited).status_code == 429
    lookup = client.post("/api/resolve", headers=headers, json={"order_id": "1042"})
    assert lookup.status_code == 200 and lookup.json()["eligible"]
    confirm = {"order_id": "1042", "confirm": True}
    refund = client.post("/api/resolve", headers=headers, json=confirm).raise_for_status().json()
    rejected = client.post(
        "/api/resolve", headers=headers, json={"order_id": "1043", "confirm": True}
    )
    assert rejected.status_code == 403
    for _ in range(30):
        before = client.get("/api/state", headers=headers).raise_for_status().json()
        if before["traces"]:
            break
        time.sleep(0.2)
    assert before["traces"]
    subprocess.run(["docker", "compose", "stop"], check=True)
    subprocess.run(["docker", "compose", "up", "-d", "--wait"], check=True)
    ready()
    with httpx.Client(base_url=str(client.base_url), trust_env=False, timeout=10) as fresh:
        after = fresh.get("/api/state", headers=headers).raise_for_status().json()
        assert after["team"] == before["team"]
        assert {row["id"] for row in before["traces"]} <= {
            row["id"] for row in after["traces"]
        }
        assert fresh.post("/api/resolve", headers=headers, json=confirm).json() == refund
    print(
        "Compose HTTP: dashboard, health, providers, authenticated chat and cache 200; "
        "blocked topic and ineligible confirmation 403; budget and RPM 429. "
        "Team key, traces and idempotent refund survived restart."
    )


if __name__ == "__main__":
    main()
