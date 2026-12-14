ALTER TABLE papers ADD COLUMN title_zh TEXT;
ALTER TABLE papers ADD COLUMN author_keywords_zh_json TEXT NOT NULL DEFAULT '[]';
ALTER TABLE paper_references ADD COLUMN bibliography_source TEXT NOT NULL DEFAULT 'pdf';
ALTER TABLE paper_references ADD COLUMN online_doi TEXT;

CREATE TABLE agent_tasks (
    id INTEGER PRIMARY KEY,
    paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK(role IN ('retrieval','translation')),
    include_body INTEGER NOT NULL DEFAULT 0 CHECK(include_body IN (0,1)),
    state TEXT NOT NULL DEFAULT 'queued' CHECK(state IN ('queued','running','succeeded','failed')),
    stage TEXT NOT NULL DEFAULT 'queued',
    doi_job_id INTEGER REFERENCES jobs(id) ON DELETE SET NULL,
    body_job_id INTEGER REFERENCES jobs(id) ON DELETE SET NULL,
    error_code TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE UNIQUE INDEX active_agent_role ON agent_tasks(paper_id,role) WHERE state IN ('queued','running');
