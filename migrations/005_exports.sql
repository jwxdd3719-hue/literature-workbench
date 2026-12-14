-- rebuild-referenced-table
CREATE TABLE exports (
    id INTEGER PRIMARY KEY,
    options_json TEXT NOT NULL,
    snapshot_relpath TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','running','succeeded','partial','failed','interrupted')),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE jobs_new (
    id INTEGER PRIMARY KEY,
    import_file_id INTEGER REFERENCES import_files(id),
    type TEXT NOT NULL DEFAULT 'pdf_import',
    status TEXT NOT NULL,
    scope_json TEXT NOT NULL DEFAULT '{}',
    retry_of_job_id INTEGER REFERENCES jobs(id),
    request_key TEXT UNIQUE,
    error_code TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    paper_id INTEGER REFERENCES papers(id) ON DELETE CASCADE,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL NOT NULL DEFAULT 0,
    export_id INTEGER REFERENCES exports(id) ON DELETE CASCADE,
    CHECK ((type='export' AND export_id IS NOT NULL AND import_file_id IS NULL AND paper_id IS NULL)
        OR (type<>'export' AND export_id IS NULL AND import_file_id IS NOT NULL))
);
INSERT INTO jobs_new(id,import_file_id,type,status,scope_json,retry_of_job_id,request_key,error_code,
                     created_at,updated_at,paper_id,attempt_count,next_attempt_at)
    SELECT id,import_file_id,type,status,scope_json,retry_of_job_id,request_key,error_code,
           created_at,updated_at,paper_id,attempt_count,next_attempt_at FROM jobs;
DROP TABLE jobs;
ALTER TABLE jobs_new RENAME TO jobs;
CREATE INDEX job_queue ON jobs(status,id);
CREATE INDEX job_file ON jobs(import_file_id,id DESC);
CREATE UNIQUE INDEX one_active_import ON jobs(import_file_id)
    WHERE type='pdf_import' AND status IN ('queued','running');
CREATE UNIQUE INDEX one_active_review ON jobs(paper_id,type)
    WHERE paper_id IS NOT NULL AND status IN ('queued','running','waiting_retry');
CREATE INDEX review_history ON jobs(paper_id,type,id DESC);
CREATE INDEX review_schedule ON jobs(status,next_attempt_at,id) WHERE paper_id IS NOT NULL;
CREATE INDEX export_job_history ON jobs(export_id,id DESC) WHERE export_id IS NOT NULL;
CREATE UNIQUE INDEX one_active_export ON jobs(export_id) WHERE export_id IS NOT NULL AND status IN ('queued','running');

CREATE TABLE export_files (
    id INTEGER PRIMARY KEY,
    export_id INTEGER NOT NULL REFERENCES exports(id) ON DELETE CASCADE,
    path TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('note','translation','index','archive')),
    paper_id INTEGER,
    section_id INTEGER,
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','running','ready','failed','interrupted')),
    error_code TEXT,
    sha256 TEXT,
    byte_size INTEGER,
    UNIQUE (export_id,path)
);

CREATE TABLE export_requests (
    request_key TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE
);
