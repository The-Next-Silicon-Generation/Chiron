# Chiron websocket contracts (v1)

REST endpoints are in `docs/api/openapi.yaml`. This file covers the two public websockets of the
backend (port 8001, no authentication — H6, risk T000 F39) and summarises the backend ↔ ML link.

Conventions shared by all messages:

- One complete JSON object (or array, dashboard snapshot only) per text frame.
- Vitals follow the CLAUDE.md glossary: `hr` (bpm), `spo2` (%), `sbp` (mmHg), `resp` (breaths/min, not the
  EKG R-R interval), `temp` (°C).
- `timestamp` is always epoch **seconds** (float); `ts` is always epoch **milliseconds** (integer).
- `astronaut_id` pattern: `^[A-Za-z0-9_\-]{1,64}$` (same as the ML service, REST and the database).
- Triage levels (CONV §5): `0` "Rangos normales" / green, `1` "Vigilancia" / amber, `2` "Atención inmediata" / red.

---

## 1. Ingest — `WS /ws/vitals` (astronaut device → backend)

### 1.1 Request (one reading per message)

```json
{"msg_id": "r-0001", "astronaut_id": "A-01", "name": "Ares", "timestamp": 1731672000.0,
 "vitals": {"hr": 72, "spo2": 98, "sbp": 118, "resp": 14, "temp": 36.7}}
```

| field | type | required | rule |
|---|---|---|---|
| `msg_id` | string, 1–64 chars | no | echoed back in the reply |
| `astronaut_id` | string | yes | id pattern |
| `name` | string, 1–64 chars | no | display name; stored, updates the crew name |
| `timestamp` | number | no | epoch seconds, finite, > 0. Missing → server receive time (`ts_source = server`, else `device`) |
| `vitals` | object | yes | keys `hr`, `spo2`, `sbp`, `resp`, `temp` only; each a JSON number or `null`; at least one non-null |

- Unknown keys (top level or in `vitals`) are rejected (catches typos such as `rr` for `resp`).
- Numbers only: strings and booleans are rejected; NaN / Infinity are rejected.
- Wide plausibility bounds (inclusive, not clinical): `hr` 0–300, `spo2` 0–100, `sbp` 0–300, `resp` 0–100, `temp` 20–45.
- Maximum message size 16 KB (UTF-8 bytes of the frame).
- `null` / missing vital = sensor dropout (the ML service forward-fills).

### 1.2 Replies — exactly one per message, in order; the connection stays open

Frames of one connection are processed one at a time. Readings of the same astronaut are processed
in arrival order also across several ingest connections (per-astronaut lock in the pipeline).
Pipeline per reading: ML `reading` → NEWS2 (with carry-forward, §2.3) → triage → full-context JSON
(§2.4) → contextual model (no-op in T001) → persist the reading **and** its triage event in one
database transaction (D25) → push to `/ws/dashboard` → ack. If the database is not available the
reading is rejected (`internal_error`) before the ML service is called.

If the transaction fails, nothing is stored (no reading, no triage event, no name or `last_seen`
change) and the reply is `internal_error`. The ML service may already have received the reading,
so resending it with the same device `timestamp` gets `skipped` from the ML service and is triaged on
NEWS2 only (`ml.status = "skipped"`, `source = "news2"`).

**Ack** — after the reading was persisted and triaged:

```json
{"type": "ack", "msg_id": "r-0001", "astronaut_id": "A-01", "ts": 1731672000000,
 "level": 1, "level_name": "Vigilancia", "source": "news2"}
```

| field | meaning |
|---|---|
| `msg_id` | request `msg_id`, or `null` |
| `ts` | reading time in epoch ms (`round(timestamp * 1000)`, or server time) |
| `level`, `level_name` | triage verdict (same as the dashboard `ml.level` / `ml.level_name`) |
| `source` | `ml` when the ML verdict passed the confidence gate, else `news2` |

**Error** — the message was not processed:

```json
{"type": "error", "msg_id": "r-0001",
 "error": {"code": "invalid_message", "message": "message validation failed",
           "details": [{"loc": ["vitals", "rr"], "msg": "Extra inputs are not permitted", "type": "extra_forbidden"}]}}
```

| `error.code` | when |
|---|---|
| `invalid_json` | frame is not valid JSON (including JSON nested too deeply to parse), or is a binary frame |
| `too_large` | frame larger than 16 KB |
| `invalid_message` | valid JSON that breaks any rule of §1.1 (`details` = list of `{loc, msg, type}`; `null` when the validator itself fails unexpectedly, D27) |
| `internal_error` | valid reading that could not be processed (e.g. database error); logged server side, `details: null`. Normally nothing is stored; resend it if needed (see §1.2 for the ML side effect). Edge case: if building the ack fails **after** the transaction committed, the reading is already stored (and pushed to `/ws/dashboard`) although the reply is `internal_error`; a resend is then stored again as a separate reading |

`msg_id` in an error is the request `msg_id` when it can be read (JSON object with a string `msg_id` of
1–64 chars), else `null` (always `null` for `too_large` and `invalid_json`, and for the last-resort
`internal_error` sent when handling the frame fails outside the steps above). The size check runs first.

Frames above the server websocket maximum frame size (uvicorn `--ws-max-size`, set to 65536 bytes in
the backend image `CMD`) never reach the handler: the server closes the connection with code `1009` (message too big) and no
`too_large` reply is sent. Frames from 16 KB + 1 byte up to that limit get the `too_large` reply.

---

## 2. Dashboard — `WS /ws/dashboard` (backend → frontend)

- Server → client only; anything the client sends is read and ignored.
- On connect: one **snapshot** frame — a JSON array with the latest message of every astronaut that has a
  triaged reading (`[]` if none), ordered by `astronaut_id`. A stored record that no longer matches the
  message contract is skipped (and logged as `dashboard_snapshot_record_invalid`), not sent.
- Then one JSON **object** per triaged reading, in processing order. No live message is lost between the
  snapshot and the live stream; the newest message may arrive twice (in the snapshot and live).
- Each client has a bounded send queue (256 frames). A client that falls that far behind is closed with
  code `1013` (try again later) and should reconnect (it gets a fresh snapshot). The same applies when one
  send takes longer than 5 s.
- On backend shutdown every dashboard connection is closed with code `1013`.
- The frontend accepts an object or an array of objects (ARCH §FRONTEND 5).
- The same object shape is returned by `GET /api/v1/crew/{id}/latest` and `/history`.

```json
{
  "astronaut_id": "A-01", "name": "Ares", "ts": 1731672000000,
  "vitals": {"hr": 72, "spo2": 98, "sbp": 118, "resp": 14, "temp": 36.7},
  "ml": {
    "triage": "amber", "label": "Vigilancia", "prob": 0.83,
    "flags": {"hr": "amber", "spo2": "green", "sbp": "green", "resp": "green", "temp": "green"},
    "level": 1, "level_name": "Vigilancia", "source": "ml", "mode": "ml", "status": "prediction",
    "model_version": "gru_v1",
    "news2": {"total": 1, "per_vital": {"hr": 0, "spo2": 0, "sbp": 0, "resp": 0, "temp": 1}},
    "shock_index": 0.61
  }
}
```

### 2.1 Field-by-field mapping

"Gate passed" = the ML reply has `type == "prediction"` **and** `zone.recommended_source == "ml"`
(the ML service already sets `recommended_source = "deterministic"` when `delta.confidence < 0.8`;
the backend does not re-check 0.8).

| field | ML mode (gate passed) | safe mode / gate failed |
|---|---|---|
| `astronaut_id` | ingest | ingest |
| `name` | ingest `name`, else stored name, else `astronaut_id` | same |
| `ts` | `round(ts_s * 1000)` (ms) | same |
| `vitals` | ingest values; `null` / missing vitals omitted | same |
| `ml.level` | `max(zone.level, news2_level)` | `news2_level` |
| `ml.triage` | level 0/1/2 → `green` / `amber` / `red` | same |
| `ml.level_name` | `"Rangos normales"` / `"Vigilancia"` / `"Atención inmediata"` | same |
| `ml.label` | = `ml.level_name` (D12, deliberate) | same |
| `ml.prob` | `delta.confidence` rounded to 2 dp | `null` |
| `ml.flags` | per present (raw) vital: worse of `zone.per_vital` (`normal`/`watch`/`alert` → `green`/`amber`/`red`) and the NEWS2 parameter colour (score 0 green, 1–2 amber, 3 red) | NEWS2 colour only |
| `ml.source` | `"ml"` | `"news2"` |
| `ml.mode` | `"ml"` | `"ml"` if the ML socket is connected, `"safe"` if disconnected |
| `ml.status` | `"prediction"` | `warming_up` / `skipped` / `error` / `unavailable` / `low_confidence` (see 2.2) |
| `ml.model_version` | reply `model_version` | last `pong` `model_version`, else `null` |
| `ml.news2` | `{total, per_vital{vital: score}}` — scored vitals: present vitals **plus vitals carried forward** (§2.3, D19); `total` and `news2_level` include them | same |
| `ml.shock_index` | `hr / sbp` of the raw reading, rounded to 2 dp; `null` if either is missing or `sbp` is 0 | same |

`vitals`, `ml.flags` and `ml.shock_index` always use the raw reading (no carry-forward); only the NEWS2
score uses carried values. A carried vital therefore appears in `ml.news2.per_vital` but not in `vitals`
or `ml.flags`.

### 2.2 `ml.status` values

| value | cause |
|---|---|
| `prediction` | ML prediction used (gate passed) |
| `low_confidence` | ML prediction with `zone.recommended_source == "deterministic"` → NEWS2 |
| `warming_up` | ML warm-up (first ~300 s per astronaut) → NEWS2 |
| `skipped` | ML `skipped` (duplicate reading for the same second): reading persisted, NEWS2 only |
| `error` | ML `error` reply (incl. "max sessions reached") → NEWS2; `mode` stays `ml` |
| `unavailable` | ML disconnected (safe mode) or reply timeout → NEWS2 |

### 2.3 NEWS2 (deterministic safety net)

RCP NEWS2 scale 1 on `resp`, `spo2`, `sbp`, `hr`, `temp`; consciousness assumed Alert, air assumed.
`news2_level`: 0 = total 0–4 and no single parameter scoring 3; 1 = total 5–6 or any single 3; 2 = total ≥ 7.
TODO(clinical review) — H7.

- **Decimal readings — upper-inclusive bands.** The RCP chart is written for integers (e.g. hr 51–90 → 0,
  91–110 → 1). A real value scores in the band whose upper bound it does not exceed: hr 90.0 → 0,
  hr 90.5 → 1; spo2 95.0 → 1, spo2 95.5 → 0; temp 38.0 → 0, temp 38.05 → 1.

  | vital | bands (upper bound inclusive → score) |
  |---|---|
  | `resp` | ≤ 8 → 3, ≤ 11 → 1, ≤ 20 → 0, ≤ 24 → 2, above → 3 |
  | `spo2` | ≤ 91 → 3, ≤ 93 → 2, ≤ 95 → 1, above → 0 |
  | `sbp` | ≤ 90 → 3, ≤ 100 → 2, ≤ 110 → 1, ≤ 219 → 0, above → 3 |
  | `hr` | ≤ 40 → 3, ≤ 50 → 1, ≤ 90 → 0, ≤ 110 → 1, ≤ 130 → 2, above → 3 |
  | `temp` | ≤ 35.0 → 3, ≤ 36.0 → 1, ≤ 38.0 → 0, ≤ 39.0 → 1, above → 2 |

- **Carry-forward (D19).** A vital that is `null` / missing in a reading is scored with the astronaut's
  last known value of that vital if it is at most **10 s** older than the reading `timestamp`
  (last known values are kept in memory per astronaut; the newest timestamp wins; they are lost on a
  backend restart). This is for NEWS2 scoring only (see §2.1). A missing vital with no recent value
  scores 0 and is listed in the full context as `missing`. Carried vitals are recorded in the full
  context (`triage.news2.carried`, §2.4).

### 2.4 Full-context JSON v1 (D20)

Built for every reading and passed to the contextual model (`NoopContextual` in T001, D4); stored in
`triage_events.context_json`. Not sent to the dashboard.

```jsonc
{
  "version": 1,
  "astronaut_id": "A-01",
  "timestamp": 1731672000.0,          // reading time, epoch seconds
  "vitals": {"hr": 72, "sbp": 118, "resp": 14, "temp": 36.7},   // raw reading, present vitals only
  "ml": {"type": "prediction", "...": "..."},                   // ML reply as received, or null
  "triage": {
    "level": 1, "level_name": "Vigilancia", "triage": "amber",
    "source": "ml", "status": "prediction", "mode": "ml", "model_version": "gru_v1",
    "confidence": 0.83,               // delta.confidence when source = ml, else null
    "flags": {"hr": "amber", "sbp": "green", "resp": "green", "temp": "green"},
    "news2": {
      "total": 0,
      "per_vital": {"hr": 0, "spo2": 0, "sbp": 0, "resp": 0, "temp": 0},
      "missing": [],                  // not present and not carried
      "carried": {"spo2": {"value": 98, "timestamp": 1731671998.0}}   // D19: carried-forward vitals
    }
  }
}
```

`triage.news2.carried` is always present in pipeline output (`{}` when nothing was carried).

---

## 3. Backend ↔ ML (summary)

Normative contract: [`vitals_ml/CONTRACT.md`](../../vitals_ml/CONTRACT.md) (v1). In Chiron:

- URL `ML_URL=ws://vitals_ml:8002/ws` (compose sets `ML_PORT=8002`); one persistent connection for all astronauts.
- Header `x-ml-token: <ML_TOKEN>` only when `ML_TOKEN` is non-empty. A wrong token is refused at the
  handshake with HTTP 403 → backend logs `ml_auth_failed`, stays in safe mode and retries with backoff.
- `reading`: `msg_id` = uuid4 hex, `timestamp` = reading time in seconds, non-null vitals only.
- `set_baseline`: sent on `PUT /api/v1/crew/{id}/baseline` (after the baseline is stored) and, for every
  stored baseline, after each (re)connect. The PUT response field `applied_to_ml` is `true` only on an ML
  `ack`; it is `false` when the ML socket is disconnected, still handshaking, timed out or replied
  `error` (D21; the stored baseline is delivered on the next (re)connect).
- Handshake baseline queue (D21): during a (re)connect handshake (socket open, `pong` + stored-baseline
  resend still running) a `set_baseline` is not sent directly; it is queued (newest per astronaut) and sent
  right after the stored-baseline resend, before the connection counts as connected. The PUT still answers
  `applied_to_ml: false`. If a queued baseline then times out, it is dropped (logged
  `ml_baseline_resend_failed`) and reaches the ML service only on the next reconnect.
- `ping` every `ML_PING_INTERVAL_S` (10 s); `pong.model_version` feeds `/ready` and `ml.model_version`.
- `reset` is not sent in T001.
- Reply matching: `msg_id` → pending request; an `error` reply with `msg_id: null` resolves the oldest pending
  request (FIFO); unknown `msg_id` → logged and dropped. Accepted limitation: a late `error` with
  `msg_id: null` for a request that already timed out resolves the next pending request instead (that
  reading falls back to NEWS2 with `status: error`).
- Timeout `ML_TIMEOUT_S` (2 s) → NEWS2 with `status: unavailable` (request removed from the pending map and the
  FIFO); 3 consecutive timeouts → reconnect. Reconnect backoff 0.5 s doubling up to `ML_RECONNECT_MAX_S` (15 s).
- Socket drop → safe mode; pending requests fail immediately (NEWS2).
- `ML_INCLUDE_FORECAST=false` (forecast not used by the backend).
- Logging (D22): the websockets library never logs below INFO, whatever `LOG_LEVEL` is (its DEBUG output
  contains handshake headers and frame payloads), so `LOG_LEVEL=DEBUG` does not enable websockets DEBUG.
  The `ML_TOKEN` value and the request headers are never logged (settings print the token as `***`).
