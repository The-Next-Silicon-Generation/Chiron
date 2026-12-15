"""
Black-box smoke test against a RUNNING container (used by CI and after deploys).

    python service/smoke_test.py --url http://localhost:8100 [--token ...]

1. waits for /health
2. streams the slow-deterioration demo case over /ws
3. checks: warm-up -> predictions, contract fields present, zone reaches at least "watch"
Exit code 0 = pass.
"""
import argparse
import asyncio
import json
import time
import urllib.request

import numpy as np
import websockets

# Self-contained on purpose: needs only numpy + websockets, not torch or the package.
VITAL_NAMES = ["hr", "spo2", "sbp", "resp", "temp"]
BASE = np.array([65.0, 98.0, 112.0, 14.0, 37.7])
NOISE = np.array([1.0, 0.2, 1.5, 0.4, 0.02])
# Slow deterioration starting at t=500 s: over 10 min HR +35, SpO2 -6, SBP -25, resp +6, temp +1
DRIFT = np.array([35, -6, -25, 6, 1.0]) / 600


def slow_deterioration(seconds: int, onset: int = 500, seed: int = 7) -> np.ndarray:
    rng = np.random.default_rng(seed)
    t = np.arange(seconds)[:, None]
    x = BASE + rng.normal(0, 1, (seconds, 5)) * NOISE + np.clip(t - onset, 0, 600) * DRIFT
    x[:, 1] = np.minimum(x[:, 1], 100)
    return x

REQUIRED = {"astronaut_id", "timestamp", "model_version", "delta", "zone", "baseline"}


def wait_health(url: str, timeout: float) -> dict:
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            with urllib.request.urlopen(f"{url}/health", timeout=3) as r:
                return json.loads(r.read())
        except Exception:
            time.sleep(1)
    raise SystemExit(f"FAIL: /health not up after {timeout}s")


async def stream(url: str, token: str | None, seconds: int) -> list:
    ws_url = url.replace("http", "ws", 1) + "/ws"
    headers = {"x-ml-token": token} if token else None
    stream_data = slow_deterioration(seconds)
    replies = []
    async with websockets.connect(ws_url, additional_headers=headers, max_size=2**22) as ws:
        for t, row in enumerate(stream_data):
            vit = {k: float(v) for k, v in zip(VITAL_NAMES, row, strict=True)}
            await ws.send(json.dumps({"type": "reading", "msg_id": str(t),
                                      "astronaut_id": "smoke", "timestamp": t, "vitals": vit}))
            replies.append(json.loads(await ws.recv()))
        await ws.send(json.dumps({"type": "reset", "astronaut_id": "smoke"}))
        await ws.recv()
    return replies


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://localhost:8100")
    ap.add_argument("--token", default=None)
    ap.add_argument("--seconds", type=int, default=1100)
    ap.add_argument("--health-timeout", type=float, default=90)
    a = ap.parse_args()

    h = wait_health(a.url, a.health_timeout)
    print("health:", h)
    t0 = time.time()
    replies = asyncio.run(stream(a.url, a.token, a.seconds))
    dt = time.time() - t0

    errors = [r for r in replies if r["type"] == "error"]
    preds = [r for r in replies if r["type"] == "prediction"]
    assert not errors, f"FAIL: errors {errors[:3]}"
    assert replies[0]["type"] == "warming_up", "FAIL: first reply should be warming_up"
    assert preds, "FAIL: no predictions"
    missing = REQUIRED - set(preds[-1])
    assert not missing, f"FAIL: contract fields missing {missing}"
    top = max(p["zone"]["level"] for p in preds)
    assert top >= 1, "FAIL: slow deterioration never reached watch"
    print(f"PASS: {len(replies)} msgs in {dt:.1f}s ({1000 * dt / len(replies):.1f} ms/msg), "
          f"{len(preds)} predictions, max zone level {top}, model {preds[-1]['model_version']}")


if __name__ == "__main__":
    main()
