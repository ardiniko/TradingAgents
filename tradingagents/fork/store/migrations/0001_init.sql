-- Decision-log store, schema v1. Statements are split with sqlite3.complete_statement
-- and run inside one BEGIN IMMEDIATE transaction by db.migrate().
-- JSON columns hold validated payloads only (MISTAKES #19: no raw CLI output).
-- Text columns are stored as-is; escaping is the renderer's job.

CREATE TABLE runs (
    id             INTEGER PRIMARY KEY,
    kind           TEXT NOT NULL CHECK (kind IN ('analysis','scan','daily','settle')),
    started_at     TEXT NOT NULL,
    finished_at    TEXT,
    status         TEXT NOT NULL DEFAULT 'running'
                   CHECK (status IN ('running','ok','degraded','failed','cancelled')),
    trigger        TEXT NOT NULL CHECK (trigger IN ('cli','timer','dashboard','scan')),
    fork_version   TEXT,
    upstream_version TEXT,
    error_category TEXT,
    notes          TEXT CHECK (notes IS NULL OR json_valid(notes))
);
CREATE INDEX idx_runs_started ON runs (started_at);
CREATE INDEX idx_runs_status ON runs (status);
CREATE INDEX idx_runs_kind ON runs (kind, started_at);

CREATE TABLE decisions (
    id             INTEGER PRIMARY KEY,
    run_id         INTEGER NOT NULL REFERENCES runs (id),
    ticker         TEXT NOT NULL,
    asset_class    TEXT,
    trade_date     TEXT NOT NULL,
    decided_at     TEXT NOT NULL,
    rating         TEXT NOT NULL,
    thesis         TEXT,
    report_path    TEXT,
    inputs_hash    TEXT,
    degraded_flags TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(degraded_flags)),
    shadow         INTEGER NOT NULL DEFAULT 0 CHECK (shadow IN (0,1)),
    role_map       TEXT CHECK (role_map IS NULL OR json_valid(role_map))
);
CREATE INDEX idx_decisions_ticker ON decisions (ticker, decided_at);
CREATE INDEX idx_decisions_trade_date ON decisions (trade_date);
CREATE INDEX idx_decisions_decided ON decisions (decided_at);
CREATE INDEX idx_decisions_run ON decisions (run_id);

CREATE TRIGGER decisions_no_update BEFORE UPDATE ON decisions
BEGIN
    SELECT RAISE(ABORT, 'decisions is append-only');
END;
CREATE TRIGGER decisions_no_delete BEFORE DELETE ON decisions
BEGIN
    SELECT RAISE(ABORT, 'decisions is append-only');
END;

CREATE TABLE role_calls (
    id            INTEGER PRIMARY KEY,
    run_id        INTEGER NOT NULL REFERENCES runs (id),
    decision_id   INTEGER REFERENCES decisions (id),
    ticker        TEXT,
    role          TEXT NOT NULL,
    provider      TEXT,
    model         TEXT,
    effort        TEXT,
    calls         INTEGER NOT NULL DEFAULT 0,
    failures      INTEGER NOT NULL DEFAULT 0,
    input_tokens  INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    wall_ms       INTEGER NOT NULL DEFAULT 0,
    fallback_from TEXT
);
CREATE INDEX idx_role_calls_run ON role_calls (run_id);
CREATE INDEX idx_role_calls_decision ON role_calls (decision_id);
CREATE INDEX idx_role_calls_provider ON role_calls (provider);

CREATE TABLE x_payloads (
    id         INTEGER PRIMARY KEY,
    run_id     INTEGER REFERENCES runs (id),
    ticker     TEXT NOT NULL,
    trade_date TEXT,
    fetched_at TEXT NOT NULL,
    status     TEXT NOT NULL,
    reason     TEXT,
    cashtag    TEXT,
    payload    TEXT CHECK (payload IS NULL OR json_valid(payload)),
    usage      TEXT CHECK (usage IS NULL OR json_valid(usage))
);
CREATE INDEX idx_x_payloads_ticker ON x_payloads (ticker, fetched_at);
CREATE INDEX idx_x_payloads_run ON x_payloads (run_id);

CREATE TABLE retail_payloads (
    id         INTEGER PRIMARY KEY,
    run_id     INTEGER REFERENCES runs (id),
    ticker     TEXT NOT NULL,
    trade_date TEXT,
    fetched_at TEXT NOT NULL,
    payload    TEXT NOT NULL CHECK (json_valid(payload))
);
CREATE INDEX idx_retail_payloads_ticker ON retail_payloads (ticker, fetched_at);
CREATE INDEX idx_retail_payloads_run ON retail_payloads (run_id);

CREATE TABLE scans (
    id               INTEGER PRIMARY KEY,
    run_id           INTEGER REFERENCES runs (id),
    created_at       TEXT NOT NULL,
    top_n            INTEGER,
    degraded         INTEGER NOT NULL DEFAULT 0 CHECK (degraded IN (0,1)),
    degraded_reasons TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(degraded_reasons)),
    sources          TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(sources)),
    items            TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(items)),
    usage            TEXT CHECK (usage IS NULL OR json_valid(usage)),
    md_path          TEXT,
    json_path        TEXT
);
CREATE INDEX idx_scans_created ON scans (created_at);
CREATE INDEX idx_scans_run ON scans (run_id);

CREATE TABLE health_snapshots (
    id       INTEGER PRIMARY KEY,
    taken_at TEXT NOT NULL,
    ok       INTEGER NOT NULL CHECK (ok IN (0,1)),
    payload  TEXT NOT NULL CHECK (json_valid(payload))
);
CREATE INDEX idx_health_taken ON health_snapshots (taken_at);

CREATE TABLE settlements (
    id                INTEGER PRIMARY KEY,
    decision_id       INTEGER NOT NULL REFERENCES decisions (id),
    horizon_days      INTEGER NOT NULL CHECK (horizon_days > 0),
    settled_at        TEXT NOT NULL,
    close_at_decision REAL,
    close_at_horizon  REAL,
    ret               REAL,
    bench_ticker      TEXT,
    bench_ret         REAL,
    excess            REAL,
    hit               INTEGER CHECK (hit IS NULL OR hit IN (0,1)),
    UNIQUE (decision_id, horizon_days)
);
CREATE INDEX idx_settlements_decision ON settlements (decision_id);

CREATE TRIGGER settlements_no_update BEFORE UPDATE ON settlements
BEGIN
    SELECT RAISE(ABORT, 'settlements is append-only');
END;
CREATE TRIGGER settlements_no_delete BEFORE DELETE ON settlements
BEGIN
    SELECT RAISE(ABORT, 'settlements is append-only');
END;

CREATE TABLE jobs (
    id             INTEGER PRIMARY KEY,
    kind           TEXT NOT NULL,
    params         TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(params)),
    status         TEXT NOT NULL DEFAULT 'queued'
                   CHECK (status IN ('queued','running','done','failed','cancelled')),
    created_at     TEXT NOT NULL,
    started_at     TEXT,
    finished_at    TEXT,
    run_id         INTEGER REFERENCES runs (id),
    pid            INTEGER,
    log_path       TEXT,
    error_category TEXT
);
CREATE INDEX idx_jobs_status ON jobs (status, id);

CREATE TABLE digests (
    id         INTEGER PRIMARY KEY,
    run_id     INTEGER REFERENCES runs (id),
    day        TEXT NOT NULL,
    md_path    TEXT,
    html_path  TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX idx_digests_day ON digests (day);
