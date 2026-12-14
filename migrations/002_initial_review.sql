CREATE TABLE categories (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    normalized_name TEXT NOT NULL UNIQUE,
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE TABLE tags (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    normalized_name TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

ALTER TABLE papers ADD COLUMN category_id INTEGER REFERENCES categories(id);
ALTER TABLE papers ADD COLUMN category_source TEXT CHECK (category_source IN ('ai', 'user'));
ALTER TABLE papers ADD COLUMN category_confirmed INTEGER NOT NULL DEFAULT 0 CHECK (category_confirmed IN (0, 1));
ALTER TABLE papers ADD COLUMN tags_confirmed INTEGER NOT NULL DEFAULT 0 CHECK (tags_confirmed IN (0, 1));
ALTER TABLE papers ADD COLUMN organization_version INTEGER NOT NULL DEFAULT 0;
CREATE INDEX papers_category ON papers(category_id, created_at DESC, id DESC);

CREATE TABLE paper_tags (
    paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
    tag_id INTEGER NOT NULL REFERENCES tags(id),
    source TEXT NOT NULL CHECK (source IN ('ai', 'user')),
    user_confirmed INTEGER NOT NULL DEFAULT 0 CHECK (user_confirmed IN (0, 1)),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    PRIMARY KEY (paper_id, tag_id)
);
CREATE INDEX paper_tags_reverse ON paper_tags(tag_id, paper_id);

CREATE TABLE translations (
    unit_id INTEGER PRIMARY KEY REFERENCES source_units(id) ON DELETE CASCADE,
    text_zh TEXT,
    state TEXT NOT NULL CHECK (state IN ('ready', 'needs_review', 'failed', 'blocked_by_source')),
    issue_codes_json TEXT NOT NULL DEFAULT '[]',
    error_code TEXT,
    model_name TEXT,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE TABLE reading_notes (
    id INTEGER PRIMARY KEY,
    paper_id INTEGER NOT NULL UNIQUE REFERENCES papers(id) ON DELETE CASCADE,
    model_name TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE TABLE note_items (
    id INTEGER PRIMARY KEY,
    note_id INTEGER NOT NULL REFERENCES reading_notes(id) ON DELETE CASCADE,
    component TEXT NOT NULL CHECK (component IN ('question', 'method', 'results', 'contribution')),
    text_zh TEXT,
    state TEXT NOT NULL CHECK (state IN ('ready', 'needs_review')),
    issue_code TEXT,
    UNIQUE (note_id, component)
);
CREATE TABLE note_evidence (
    id INTEGER PRIMARY KEY,
    item_id INTEGER NOT NULL REFERENCES note_items(id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL,
    unit_id INTEGER REFERENCES source_units(id) ON DELETE CASCADE,
    section_id INTEGER REFERENCES sections(id) ON DELETE CASCADE,
    char_from INTEGER,
    char_to INTEGER,
    quote TEXT,
    page_from INTEGER,
    page_to INTEGER,
    locations_json TEXT NOT NULL,
    CHECK (unit_id IS NOT NULL OR section_id IS NOT NULL),
    UNIQUE (item_id, ordinal)
);

ALTER TABLE jobs ADD COLUMN paper_id INTEGER REFERENCES papers(id) ON DELETE CASCADE;
ALTER TABLE jobs ADD COLUMN attempt_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE jobs ADD COLUMN next_attempt_at REAL NOT NULL DEFAULT 0;
DROP INDEX one_active_import;
CREATE UNIQUE INDEX one_active_import ON jobs(import_file_id)
    WHERE type='pdf_import' AND status IN ('queued', 'running');
CREATE UNIQUE INDEX one_active_review ON jobs(paper_id, type)
    WHERE paper_id IS NOT NULL AND status IN ('queued', 'running', 'waiting_retry');
CREATE INDEX review_history ON jobs(paper_id, type, id DESC);
CREATE INDEX review_schedule ON jobs(status, next_attempt_at, id) WHERE paper_id IS NOT NULL;
