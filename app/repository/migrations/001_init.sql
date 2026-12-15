-- 001_init: initial Chiron schema (T001).
-- Times are epoch seconds (REAL). The runner wraps this file in a transaction
-- and records it in schema_migrations; do not add BEGIN/COMMIT here.

CREATE TABLE astronauts (
    id          TEXT PRIMARY KEY
                CHECK (length(id) BETWEEN 1 AND 64 AND id NOT GLOB '*[^A-Za-z0-9_-]*'),
    name        TEXT NOT NULL CHECK (length(name) BETWEEN 1 AND 64),
    created_at  REAL NOT NULL,
    last_seen   REAL                                  -- ts of the latest reading, NULL if none
);

-- Flight-surgeon baseline (glossary "Baseline"); re-sent to the ML service on every (re)connect.
CREATE TABLE baselines (
    astronaut_id TEXT PRIMARY KEY REFERENCES astronauts(id) ON DELETE CASCADE,
    hr           REAL NOT NULL,
    spo2         REAL NOT NULL,
    sbp          REAL NOT NULL,
    resp         REAL NOT NULL,
    temp         REAL NOT NULL,
    updated_at   REAL NOT NULL
);

-- One row per ingest message. NULL vital = sensor dropout.
CREATE TABLE readings (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    astronaut_id TEXT NOT NULL REFERENCES astronauts(id) ON DELETE CASCADE,
    msg_id       TEXT,                                -- sender msg_id, if any
    ts           REAL NOT NULL,                       -- device timestamp, else server receive time
    ts_source    TEXT NOT NULL CHECK (ts_source IN ('device', 'server')),
    received_at  REAL NOT NULL,                       -- server receive time
    hr           REAL,
    spo2         REAL,
    sbp          REAL,
    resp         REAL,
    temp         REAL
);
CREATE INDEX idx_readings_astronaut_ts ON readings (astronaut_id, ts);

-- Triage verdict of one reading (exactly one per reading).
CREATE TABLE triage_events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    reading_id    INTEGER NOT NULL UNIQUE REFERENCES readings(id) ON DELETE CASCADE,
    astronaut_id  TEXT NOT NULL REFERENCES astronauts(id) ON DELETE CASCADE,
    ts            REAL NOT NULL,                      -- same as readings.ts
    level         INTEGER NOT NULL CHECK (level IN (0, 1, 2)),
    level_name    TEXT NOT NULL CHECK (level_name IN ('Rangos normales', 'Vigilancia', 'Atención inmediata')),
    triage        TEXT NOT NULL CHECK (triage IN ('green', 'amber', 'red')),
    source        TEXT NOT NULL CHECK (source IN ('ml', 'news2')),
    mode          TEXT NOT NULL CHECK (mode IN ('ml', 'safe')),
    status        TEXT NOT NULL                       -- dashboard ml.status (MlStatus)
                  CHECK (status IN ('prediction','warming_up','skipped','error','unavailable','low_confidence')),
    model_version TEXT,
    news2_total   INTEGER NOT NULL,
    prob          REAL,
    ml_json       TEXT NOT NULL,                      -- dashboard `ml` block (JSON)
    context_json  TEXT,                               -- full-context JSON v1 (ML reply + triage), contextual model input
    created_at    REAL NOT NULL
);
CREATE INDEX idx_triage_astronaut_ts ON triage_events (astronaut_id, ts);
