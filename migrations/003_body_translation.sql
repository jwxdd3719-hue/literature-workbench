CREATE TABLE job_items (
    id INTEGER PRIMARY KEY,
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    unit_id INTEGER NOT NULL REFERENCES source_units(id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('pending','running','retry_wait','done','review','failed','interrupted')),
    attempt_count INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL NOT NULL DEFAULT 0,
    error_code TEXT,
    run_id TEXT,
    reused INTEGER NOT NULL DEFAULT 0 CHECK (reused IN (0,1)),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    UNIQUE (job_id, unit_id)
);
CREATE INDEX job_item_schedule ON job_items(state, next_attempt_at, job_id, ordinal);
CREATE INDEX job_item_progress ON job_items(job_id, state, ordinal);
CREATE INDEX job_item_unit_history ON job_items(unit_id, job_id DESC);

CREATE TABLE body_job_requests (
    request_key TEXT PRIMARY KEY,
    request_digest TEXT NOT NULL,
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE
);

ALTER TABLE translations ADD COLUMN segments_json TEXT NOT NULL DEFAULT '[]';

CREATE TABLE paper_terms (
    paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
    term_key TEXT NOT NULL,
    term_en TEXT NOT NULL,
    term_zh TEXT NOT NULL,
    source_unit_id INTEGER NOT NULL REFERENCES source_units(id) ON DELETE CASCADE,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    PRIMARY KEY (paper_id, term_key)
);
