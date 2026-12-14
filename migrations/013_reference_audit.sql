-- Raw paper_references and all DOI job foreign keys remain intact.
CREATE TABLE ref_runs (
 id INTEGER PRIMARY KEY, paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
 fingerprint TEXT NOT NULL, input_json TEXT NOT NULL, model TEXT NOT NULL,
 state TEXT NOT NULL, stage TEXT NOT NULL DEFAULT 'split', error TEXT,
 done INTEGER DEFAULT 0,total INTEGER DEFAULT 0,
 created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX ref_queue ON ref_runs(state,id);
CREATE INDEX ref_paper ON ref_runs(paper_id,id);
CREATE TABLE ref_calls (
 id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES ref_runs(id) ON DELETE CASCADE,
 stage TEXT NOT NULL, signature TEXT NOT NULL, model TEXT NOT NULL,
 response TEXT, tokens_in INTEGER,tokens_out INTEGER,total INTEGER, source TEXT DEFAULT 'unknown',
 created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX ref_checkpoint ON ref_calls(run_id,stage,signature);
CREATE TABLE ref_versions (
 id INTEGER PRIMARY KEY, paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
 run_id INTEGER NOT NULL REFERENCES ref_runs(id) ON DELETE CASCADE, parent INTEGER,
 rows_json TEXT NOT NULL, changes_json TEXT NOT NULL, action TEXT NOT NULL, created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX ref_history ON ref_versions(paper_id,id);
CREATE TABLE ref_choices (
 paper_id INTEGER REFERENCES papers(id) ON DELETE CASCADE, evidence TEXT, choice TEXT,
 PRIMARY KEY(paper_id,evidence)
);
ALTER TABLE tex_tasks ADD COLUMN readable_version TEXT;
ALTER TABLE tex_tasks ADD COLUMN reference_version INTEGER;
CREATE TABLE pdf_positions (
 paper_id INTEGER REFERENCES papers(id) ON DELETE CASCADE, kind TEXT, version TEXT,
 page INTEGER, zoom REAL, scroll REAL, horizontal REAL, PRIMARY KEY(paper_id,kind)
);
