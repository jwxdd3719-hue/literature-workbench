ALTER TABLE papers ADD COLUMN archived_at TEXT;
CREATE INDEX paper_archive ON papers(archived_at, created_at DESC, id DESC);

CREATE TABLE translation_revisions (
    id INTEGER PRIMARY KEY,
    unit_id INTEGER NOT NULL REFERENCES source_units(id) ON DELETE CASCADE,
    text_zh TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('manual','restored','archive')),
    restored_from INTEGER REFERENCES translation_revisions(id),
    archive_key TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    UNIQUE (unit_id, archive_key)
);
CREATE INDEX translation_revision_latest ON translation_revisions(unit_id, id DESC);
