"""Synthetic resource benchmark for the isolated Relay Compose test stack."""

import asyncio
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx

SLICE = Path("/sys/fs/cgroup/relaybench.slice")
MIB = 1024**2


def compose(*args):
    return subprocess.check_output(["docker", "compose", *args], text=True).strip()


def sample(phase, workload):
    samples = []
    stop = threading.Event()

    def collect():
        while not stop.is_set():
            samples.append(int((SLICE / "memory.current").read_text()))
            stop.wait(0.02)

    monitor = threading.Thread(target=collect)
    monitor.start()
    try:
        workload()
    finally:
        stop.set()
        monitor.join()
        stats = subprocess.check_output(
            ["docker", "stats", "--no-stream", "--format", "{{.Name}} {{.MemUsage}} {{.PIDs}}",
             *compose("ps", "-q").splitlines()],
            text=True,
        ).strip()
        print(json.dumps(dict(
            phase=phase, samples=len(samples), sampled_peak_mib=round(max(samples) / MIB, 1),
            kernel_peak_mib=round(int((SLICE / "memory.peak").read_text()) / MIB, 1),
            docker=stats.splitlines(),
            events=(SLICE / "memory.events").read_text().splitlines(),
        )), flush=True)


def redis_metrics():
    memory = compose("exec", "-T", "redis", "redis-cli", "info", "memory")
    print("Redis", [row for row in memory.splitlines() if row.startswith(
        ("used_memory:", "used_memory_rss:", "used_memory_peak:")
    )], "keys", compose("exec", "-T", "redis", "redis-cli", "dbsize"), flush=True)


def run():
    from test_relay import call, client, new, load, main

    sample("startup", lambda: compose("up", "-d", "--wait", "--wait-timeout", "120"))
    assert client.get("/health").raise_for_status().json()["demo"]
    sample("idle", lambda: time.sleep(8))
    redis_metrics()
    headers = new(rpm=500, budget_inr=5)
    sample("normal contract, chat and refund", main)
    sample("50 simultaneous SSE requests", lambda: asyncio.run(load()))

    def evaluations():
        teams = [new(rpm=150, budget_inr=5) for _ in range(4)]
        dataset = [
            {"input": "eligible" if i % 2 == 0 else "ineligible",
             "expected": "approve" if i % 2 == 0 else "deny"}
            for i in range(10)
        ]
        for team in teams:
            client.post("/api/runs", headers=team, json={"dataset": dataset}).raise_for_status()
        deadline = time.monotonic() + 90
        pending = teams[:]
        while pending and time.monotonic() < deadline:
            for team in pending[:]:
                result = client.get("/api/state", headers=team).raise_for_status().json()["runs"]
                if result:
                    assert len(result[0]["rows"]) == 4
                    assert all(row["errors"] == 0 and row["accuracy"] == 100 for row in result[0]["rows"])
                    pending.remove(team)
            time.sleep(0.15)
        assert not pending

    def refunds():
        lookup = client.post("/api/resolve", headers=headers, json={"order_id": "1042"})
        assert lookup.raise_for_status().json()["eligible"]
        body = {"order_id": "1042", "confirm": True}
        first = client.post("/api/resolve", headers=headers, json=body).raise_for_status().json()
        assert first == client.post("/api/resolve", headers=headers, json=body).raise_for_status().json()
        assert client.post("/api/resolve", headers=headers,
                           json={"order_id": "1043", "confirm": True}).status_code == 403

    def redis_growth():
        for i in range(300):
            # The first character identifies the case without introducing digits.
            text = f"Describe shipping options for {chr(97+i//26)}{chr(97+i%26)} fruit"
            call(headers, text).raise_for_status()
        redis_metrics()

    sample("four queued evaluation jobs", evaluations)
    sample("refund operations", refunds)
    sample("300 synthetic cache and trace writes", redis_growth)
    assert "oom_kill 0" in (SLICE / "memory.events").read_text()
    print("PASS: complete demo workload", flush=True)


def embedding():
    import platform
    import resource

    import cache
    import onnxruntime

    cache.demo = False
    texts = ["What is the refund policy?", "How do refunds work?", "Explain annual rainfall."]
    start = time.monotonic()
    vectors = [cache.embed(text) for text in texts]
    assert {len(vector) for vector in vectors} == {384}
    dot = lambda a, b: sum(x * y for x, y in zip(a, b))
    assert dot(vectors[0], vectors[1]) > dot(vectors[0], vectors[2])
    print(json.dumps(dict(
        phase="native FastEmbed", architecture=platform.machine(), onnxruntime=onnxruntime.__version__,
        dimensions=384, process_peak_rss_mib=round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024, 1),
        container_peak_mib=round(int(Path("/sys/fs/cgroup/memory.peak").read_text())/MIB, 1),
        elapsed_seconds=round(time.monotonic() - start, 2),
    )), flush=True)
    if "--hold" in sys.argv:
        # Keep the model resident while the demo gateway handles an SSE burst.
        until = time.monotonic() + 15
        while time.monotonic() < until:
            cache.embed(texts[0])
            time.sleep(0.1)


if __name__ == "__main__":
    if "--embed" in sys.argv:
        embedding()
    else:
        run()
