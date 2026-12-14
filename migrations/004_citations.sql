-- storage_state tracks publication of the PDF bytes. version_state gates library visibility.
ALTER TABLE papers ADD COLUMN version_state TEXT NOT NULL DEFAULT 'ready'
    CHECK (version_state IN ('ready','awaiting_decision','withdrawn'));
ALTER TABLE papers ADD COLUMN title_key TEXT;
ALTER TABLE papers ADD COLUMN first_author_key TEXT;
ALTER TABLE papers ADD COLUMN doi_key TEXT;
ALTER TABLE papers ADD COLUMN verified_doi TEXT;
ALTER TABLE papers ADD COLUMN doi_state TEXT;
ALTER TABLE papers ADD COLUMN doi_source TEXT;
ALTER TABLE papers ADD COLUMN doi_checked_at TEXT;
ALTER TABLE papers ADD COLUMN doi_metadata_json TEXT NOT NULL DEFAULT '{}';
ALTER TABLE papers ADD COLUMN doi_error_code TEXT;
ALTER TABLE papers ADD COLUMN citations_prepared INTEGER NOT NULL DEFAULT 0;
ALTER TABLE import_files ADD COLUMN decision TEXT CHECK (decision IN ('keep_separate','skip'));

ALTER TABLE paper_references ADD COLUMN title TEXT;
ALTER TABLE paper_references ADD COLUMN authors_json TEXT NOT NULL DEFAULT '[]';
ALTER TABLE paper_references ADD COLUMN year INTEGER;
ALTER TABLE paper_references ADD COLUMN venue TEXT;
ALTER TABLE paper_references ADD COLUMN title_key TEXT;
ALTER TABLE paper_references ADD COLUMN first_author_key TEXT;
ALTER TABLE paper_references ADD COLUMN verified_doi TEXT;
ALTER TABLE paper_references ADD COLUMN doi_state TEXT NOT NULL DEFAULT 'pending';
ALTER TABLE paper_references ADD COLUMN doi_source TEXT;
ALTER TABLE paper_references ADD COLUMN doi_checked_at TEXT;
ALTER TABLE paper_references ADD COLUMN doi_error_code TEXT;
ALTER TABLE paper_references ADD COLUMN target_paper_id INTEGER REFERENCES papers(id) ON DELETE SET NULL;
ALTER TABLE paper_references ADD COLUMN match_state TEXT NOT NULL DEFAULT 'unmatched';
ALTER TABLE paper_references ADD COLUMN match_basis TEXT;

CREATE INDEX paper_book_key ON papers(title_key,first_author_key,year);
CREATE INDEX paper_doi_key ON papers(doi_key);
CREATE INDEX paper_verified_doi ON papers(verified_doi);
CREATE INDEX reference_book_key ON paper_references(title_key,first_author_key,year);
CREATE INDEX reference_verified_doi ON paper_references(verified_doi);
CREATE INDEX reference_target ON paper_references(target_paper_id);

CREATE TABLE doi_job_items (
    id INTEGER PRIMARY KEY,
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    reference_id INTEGER REFERENCES paper_references(id) ON DELETE CASCADE,
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','running','retry_wait','done','failed','interrupted')),
    attempt_count INTEGER NOT NULL DEFAULT 0,
    error_code TEXT,
    next_attempt_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX doi_job_schedule ON doi_job_items(job_id,state,next_attempt_at,id);
CREATE UNIQUE INDEX doi_job_reference ON doi_job_items(job_id,reference_id) WHERE reference_id IS NOT NULL;
CREATE UNIQUE INDEX doi_job_paper ON doi_job_items(job_id) WHERE reference_id IS NULL;
