-- schema v4: analysis run provenance + taxonomy re-pin audit (additive).
--
-- ``runs`` records each analysis/scan run so a persisted suggestion can be
-- traced to the exact configuration that produced it (the "no silent
-- downgrade" evidence trail). ``taxonomy_pins`` is the append-only audit of
-- every explicit re-pin (from-version -> to-version); the pinned version of
-- record stays in ``library_meta``.

CREATE TABLE runs (
    id                     TEXT PRIMARY KEY,
    kind                   TEXT NOT NULL CHECK (kind IN ('scan', 'analyze', 'apply', 'undo')),
    status                 TEXT NOT NULL DEFAULT 'running'
                           CHECK (status IN ('running', 'completed', 'failed', 'cancelled')),
    taxonomy_version       TEXT NOT NULL,
    analysis_config_json   TEXT,
    summary                TEXT,
    progress_done          INTEGER NOT NULL DEFAULT 0 CHECK (progress_done >= 0),
    progress_total         INTEGER NOT NULL DEFAULT 0 CHECK (progress_total >= 0),
    started_at             TEXT NOT NULL,
    updated_at             TEXT NOT NULL,
    finished_at            TEXT
);

CREATE INDEX idx_runs_status ON runs (status);

CREATE TABLE taxonomy_pins (
    id            INTEGER PRIMARY KEY,
    from_version  TEXT NOT NULL,
    to_version    TEXT NOT NULL,
    actor         TEXT NOT NULL,
    created_at    TEXT NOT NULL
);
