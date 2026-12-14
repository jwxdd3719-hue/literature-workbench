CREATE TABLE research_identity(uuid TEXT PRIMARY KEY);
INSERT INTO research_identity VALUES(lower(hex(randomblob(16))));
ALTER TABLE research_state ADD COLUMN epoch INTEGER NOT NULL DEFAULT 0;
ALTER TABLE research_state ADD COLUMN metadata TEXT NOT NULL DEFAULT '{}';
CREATE TABLE research_queue(paper INTEGER PRIMARY KEY REFERENCES papers ON DELETE CASCADE, pending INTEGER NOT NULL DEFAULT 1);
CREATE TABLE research_runs(id INTEGER PRIMARY KEY, created_at TEXT DEFAULT CURRENT_TIMESTAMP,
 kind TEXT NOT NULL, status TEXT NOT NULL, total INTEGER NOT NULL, done INTEGER NOT NULL DEFAULT 0,
 binding TEXT NOT NULL, version INTEGER NOT NULL, token TEXT UNIQUE, generation INTEGER NOT NULL DEFAULT 0,
 removed_at TEXT, error TEXT, revoked INTEGER NOT NULL DEFAULT 0);
CREATE TABLE research_calls(
 id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL UNIQUE, run INTEGER REFERENCES research_runs,
 state TEXT NOT NULL, reserve INTEGER NOT NULL, usage TEXT, created TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE research_suggestions(
 id INTEGER PRIMARY KEY, paper INTEGER NOT NULL REFERENCES papers ON DELETE CASCADE,
 fingerprint TEXT NOT NULL, signature TEXT NOT NULL, version INTEGER NOT NULL, rev INTEGER NOT NULL,
 epoch INTEGER NOT NULL, generation INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL,
 origin TEXT NOT NULL, result TEXT NOT NULL, created TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE INDEX research_by_paper ON research_suggestions(paper,status);
CREATE INDEX research_by_status ON research_suggestions(status,version);
CREATE UNIQUE INDEX research_active ON research_suggestions(fingerprint) WHERE status IN ('pending','insufficient','conflict');
CREATE TABLE research_reviews(id INTEGER PRIMARY KEY, token TEXT UNIQUE, action TEXT NOT NULL,
 created TEXT DEFAULT CURRENT_TIMESTAMP, undone INTEGER DEFAULT 0);
CREATE TABLE research_decisions(batch INTEGER REFERENCES research_reviews, paper INTEGER REFERENCES papers ON DELETE CASCADE,
 suggestion INTEGER, before_json TEXT, after_json TEXT, action TEXT, reversed INTEGER DEFAULT 0, PRIMARY KEY(batch,paper));
CREATE TABLE research_refusals(paper INTEGER REFERENCES papers ON DELETE CASCADE, signature TEXT, batch INTEGER, PRIMARY KEY(paper,signature));
CREATE TRIGGER research_new_event AFTER UPDATE OF storage_state,version_state,verified_doi ON papers
 WHEN new.storage_state IS NOT old.storage_state OR new.version_state IS NOT old.version_state OR new.verified_doi IS NOT old.verified_doi
 BEGIN
 UPDATE research_state SET epoch=epoch+1 WHERE paper=new.id;
 INSERT INTO research_queue(paper) VALUES(new.id) ON CONFLICT(paper) DO UPDATE SET pending=1;
END;
CREATE TRIGGER research_obsolete AFTER UPDATE OF rev,epoch,metadata ON research_state
 BEGIN
 UPDATE research_suggestions SET status='stale',generation=generation+1 WHERE paper=new.paper AND status IN ('pending','conflict','insufficient');
END;
CREATE TRIGGER research_new_rules AFTER INSERT ON research_versions BEGIN
 UPDATE research_suggestions SET status='stale',generation=generation+1 WHERE status IN ('pending','conflict','insufficient');
END;
CREATE TABLE research_quotes(id TEXT PRIMARY KEY, session TEXT, expires INTEGER, binding TEXT, rate TEXT, papers TEXT, ceiling INTEGER, purpose TEXT, revoked INTEGER DEFAULT 0);
CREATE TABLE research_items(run INTEGER REFERENCES research_runs, paper INTEGER REFERENCES papers, fingerprint TEXT,
 state TEXT, call TEXT REFERENCES research_calls, reason TEXT, PRIMARY KEY(run,paper));
CREATE INDEX research_items_state ON research_items(state,run);
CREATE TABLE research_cache(fingerprint TEXT PRIMARY KEY, result TEXT NOT NULL, call TEXT REFERENCES research_calls);
CREATE TABLE research_grants(id INTEGER PRIMARY KEY CHECK(id=1),version INTEGER,binding TEXT,expires INTEGER,rate TEXT,ceiling INTEGER);
CREATE TRIGGER research_metadata_changed AFTER UPDATE OF title,author_keywords_json ON papers
 WHEN new.title IS NOT old.title OR new.author_keywords_json IS NOT old.author_keywords_json
 BEGIN UPDATE research_state SET epoch=epoch+1 WHERE paper=new.id; END;
ALTER TABLE import_policy ADD COLUMN classify INTEGER NOT NULL DEFAULT 0;
ALTER TABLE research_queue ADD COLUMN auto_token TEXT;
ALTER TABLE research_grants ADD COLUMN token TEXT;
ALTER TABLE research_grants ADD COLUMN instance TEXT;
ALTER TABLE research_runs ADD COLUMN grant_token TEXT;
CREATE INDEX research_fingerprints ON research_items(fingerprint,state);
