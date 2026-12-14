CREATE TABLE research_reference_pages (
    id TEXT PRIMARY KEY REFERENCES research_searches(id),
    lookup TEXT NOT NULL,
    scope TEXT NOT NULL,
    records TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX research_reference_lookup ON research_reference_pages(lookup);

CREATE TABLE research_reference_drafts (
    id INTEGER PRIMARY KEY,
    topic TEXT NOT NULL,
    rows TEXT NOT NULL,
    pages TEXT NOT NULL DEFAULT '[]',
    rev INTEGER NOT NULL DEFAULT 0,
    created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE research_reference_quotes (
    token TEXT PRIMARY KEY REFERENCES research_quotes(id) ON DELETE CASCADE,
    pages TEXT NOT NULL
);

UPDATE research_quotes SET revoked=1 WHERE purpose='evidence';
