CREATE TABLE research_examples(
 paper INTEGER PRIMARY KEY REFERENCES papers ON DELETE CASCADE, rev INTEGER NOT NULL, version INTEGER NOT NULL,
 enabled INTEGER NOT NULL DEFAULT 1, created TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE research_preferences(id INTEGER PRIMARY KEY CHECK(id=1),months INTEGER DEFAULT 0,
 due TEXT,case_epoch INTEGER DEFAULT 0);
INSERT INTO research_preferences(id) VALUES(1);
CREATE TABLE research_ignored(signature TEXT PRIMARY KEY);
ALTER TABLE research_state ADD COLUMN automatic INTEGER NOT NULL DEFAULT 0;
ALTER TABLE research_state ADD COLUMN touched INTEGER NOT NULL DEFAULT 0;
UPDATE research_state SET touched=1 WHERE rev>0 OR original IS NOT NULL;
CREATE TABLE research_calibration(domain TEXT REFERENCES research_nodes,binding TEXT,version INTEGER,
 trials INTEGER,hits INTEGER,violations INTEGER,threshold REAL,gap REAL,enabled INTEGER DEFAULT 0,
 frozen INTEGER DEFAULT 0,PRIMARY KEY(domain,binding,version));
CREATE INDEX research_stats ON papers(storage_state,version_state,archived_at,year);
CREATE INDEX research_queue_pending ON research_queue(pending,paper);
CREATE TABLE research_restores(version INTEGER PRIMARY KEY REFERENCES research_versions,source INTEGER,changes TEXT);
CREATE TABLE research_shadow(suggestion INTEGER PRIMARY KEY REFERENCES research_suggestions ON DELETE CASCADE,
 binding TEXT NOT NULL, gap REAL NOT NULL CHECK(gap BETWEEN 0 AND 1));

CREATE TRIGGER research_case_change AFTER UPDATE OF rev,epoch ON research_state
 WHEN EXISTS(SELECT 1 FROM research_examples WHERE paper=new.paper AND enabled=1)
 BEGIN
 UPDATE research_examples SET enabled=0 WHERE paper=new.paper;
 UPDATE research_preferences SET case_epoch=case_epoch+1;
 UPDATE research_suggestions SET status='stale',generation=generation+1
 WHERE origin='case' AND status IN ('pending','insufficient','conflict');
END;
