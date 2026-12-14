CREATE TABLE papers (
    id INTEGER PRIMARY KEY,
    original_name TEXT NOT NULL,
    pdf_relpath TEXT UNIQUE,
    sha256 TEXT NOT NULL UNIQUE,
    byte_size INTEGER NOT NULL,
    page_count INTEGER NOT NULL,
    title TEXT,
    authors_json TEXT NOT NULL,
    year INTEGER,
    author_keywords_json TEXT NOT NULL,
    raw_doi TEXT,
    field_states_json TEXT NOT NULL,
    parser_version TEXT NOT NULL,
    parse_state TEXT NOT NULL CHECK (parse_state IN ('ready', 'needs_review')),
    storage_state TEXT NOT NULL CHECK (storage_state IN ('staging', 'ready')),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE INDEX papers_created ON papers(created_at DESC, id DESC);

CREATE TABLE pdf_blocks (
    paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
    page_no INTEGER NOT NULL,
    block_no INTEGER NOT NULL,
    raw_text TEXT NOT NULL,
    spans_json TEXT NOT NULL,
    bbox_json TEXT NOT NULL,
    role TEXT NOT NULL,
    PRIMARY KEY (paper_id, page_no, block_no)
);

CREATE TABLE sections (
    id INTEGER PRIMARY KEY,
    paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
    parent_id INTEGER REFERENCES sections(id),
    ordinal INTEGER NOT NULL,
    title TEXT NOT NULL,
    page_from INTEGER NOT NULL,
    page_to INTEGER NOT NULL,
    parse_state TEXT NOT NULL,
    issue_codes_json TEXT NOT NULL,
    UNIQUE (paper_id, ordinal)
);

CREATE TABLE source_units (
    id INTEGER PRIMARY KEY,
    paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
    section_id INTEGER REFERENCES sections(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('abstract', 'body')),
    ordinal INTEGER NOT NULL,
    original_text TEXT NOT NULL,
    page_from INTEGER NOT NULL,
    page_to INTEGER NOT NULL,
    parse_state TEXT NOT NULL,
    issue_codes_json TEXT NOT NULL,
    locations_json TEXT NOT NULL,
    protected_spans_json TEXT NOT NULL,
    CHECK ((kind = 'abstract' AND section_id IS NULL) OR (kind = 'body' AND section_id IS NOT NULL)),
    UNIQUE (paper_id, kind, ordinal)
);
CREATE UNIQUE INDEX one_abstract ON source_units(paper_id) WHERE kind = 'abstract';
CREATE INDEX unit_section ON source_units(paper_id, section_id, ordinal);

CREATE TABLE paper_references (
    id INTEGER PRIMARY KEY,
    source_paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL,
    original_number TEXT,
    raw_citation TEXT NOT NULL,
    raw_doi TEXT,
    locations_json TEXT NOT NULL,
    parse_state TEXT NOT NULL,
    issue_codes_json TEXT NOT NULL,
    UNIQUE (source_paper_id, ordinal)
);

CREATE TABLE import_batches (
    id INTEGER PRIMARY KEY,
    request_key TEXT UNIQUE,
    request_digest TEXT NOT NULL,
    file_count INTEGER NOT NULL CHECK(file_count BETWEEN 1 AND 20),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE import_files (
    id INTEGER PRIMARY KEY,
    batch_id INTEGER NOT NULL REFERENCES import_batches(id),
    ordinal INTEGER NOT NULL,
    original_name TEXT NOT NULL,
    staging_relpath TEXT,
    sha256 TEXT,
    byte_size INTEGER NOT NULL,
    paper_id INTEGER REFERENCES papers(id) ON DELETE SET NULL,
    duplicate_paper_id INTEGER REFERENCES papers(id),
    state TEXT NOT NULL,
    stage TEXT NOT NULL,
    error_code TEXT,
    UNIQUE (batch_id, ordinal)
);
CREATE INDEX import_file_paper ON import_files(paper_id);

CREATE TABLE jobs (
    id INTEGER PRIMARY KEY,
    import_file_id INTEGER NOT NULL REFERENCES import_files(id),
    type TEXT NOT NULL DEFAULT 'pdf_import',
    status TEXT NOT NULL,
    scope_json TEXT NOT NULL DEFAULT '{}',
    retry_of_job_id INTEGER REFERENCES jobs(id),
    request_key TEXT UNIQUE,
    error_code TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE INDEX job_queue ON jobs(status, id);
CREATE INDEX job_file ON jobs(import_file_id, id DESC);
CREATE UNIQUE INDEX one_active_import ON jobs(import_file_id) WHERE status IN ('queued', 'running');
