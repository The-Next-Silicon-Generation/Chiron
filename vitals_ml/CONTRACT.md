# Backend ↔ ML WebSocket contract (v1)

> **Chiron deployment note:** in Chiron the URL is `ws://vitals_ml:8002/ws`
> (compose sets `ML_PORT=8002`). The rest of this contract is unchanged from the imported package.

- URL (inside the compose network): `ws://ml:8100/ws`
- Auth: header `x-ml-token: <ML_TOKEN>` when `ML_TOKEN` is set (connection refused with 403 otherwise)
- One persistent connection for all astronauts. **Every message gets exactly one reply**, in order.
  `msg_id` (optional, ≤ 64 chars) is echoed back so the backend can match replies.
- Max message size 16 KB. Unknown fields are rejected (catches typos like `rr` for `resp`).
- If the socket drops or `/health` fails → backend switches to NEWS2-only mode.

## Backend → ML

```json
{"type": "reading", "msg_id": "123", "astronaut_id": "A1", "timestamp": 1731672000.0,
 "vitals": {"hr": 72, "spo2": 98, "sbp": 118, "resp": 14, "temp": 36.7}}
```
`timestamp` in seconds. Any vital may be omitted or `null` (sensor dropout → forward-filled).
Units: hr bpm, spo2 %, sbp mmHg, resp breaths/min, temp °C.

```json
{"type": "set_baseline", "astronaut_id": "A1", "baseline": {"hr": 65, "spo2": 98, "sbp": 112, "resp": 14, "temp": 37.7}}
{"type": "reset", "astronaut_id": "A1"}
{"type": "ping"}
```

## ML → Backend

| `type` | When |
|---|---|
| `warming_up` | first ~300 s per astronaut (window + personal baseline filling) |
| `prediction` | every reading after warm-up |
| `skipped` | duplicate reading for the same second |
| `ack` | reply to `set_baseline` / `reset` |
| `pong` | reply to `ping` (includes `model_version`) |
| `error` | invalid message (`error` explains why); the connection stays open |

`prediction` payload (abridged):

```json
{
  "type": "prediction", "msg_id": "123", "astronaut_id": "A1", "timestamp": 1731672000.0,
  "model_version": "gru_v1", "status": "ok", "horizon_s": 120, "sample_rate_hz": 1.0,
  "baseline": {"hr": 65.0, "spo2": 98.0, "sbp": 112.0, "resp": 14.0, "temp": 37.7},
  "delta": {
    "per_vital": {"hr": {"window": 0.12, "window_lo": 0.08, "window_hi": 0.16, "observed": 0.05,
                         "session": 0.10, "danger_window": 0.12, "danger_session": 0.10,
                         "danger_observed": 0.05, "danger_observed_session": 0.04, "confidence": 0.83}, "...": {}},
    "shock_index_delta": 0.15, "shock_index_observed": 0.06, "confidence": 0.81
  },
  "zone": {
    "overall": "watch", "level": 1,
    "per_vital": {"hr": "watch", "spo2": "normal", "sbp": "normal", "resp": "normal", "temp": "normal"},
    "shock_index": "normal",
    "reasons": [{"vital": "hr", "metric": "window_delta", "zone": "watch", "score": 0.12, "threshold": 0.1568}],
    "low_confidence": false,
    "recommended_source": "ml"
  },
  "forecast": {"hr": {"p10": [...120 values], "p50": [...], "p90": [...]}, "...": {}}
}
```

`forecast` is omitted when `ML_INCLUDE_FORECAST=false`.
**Backend rule:** if `zone.recommended_source == "deterministic"`, prefer the NEWS2 verdict.
