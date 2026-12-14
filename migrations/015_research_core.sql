CREATE TABLE research_versions(
 id INTEGER PRIMARY KEY, created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 snapshot TEXT NOT NULL CHECK(json_valid(snapshot))
);
INSERT INTO research_versions VALUES(0,CURRENT_TIMESTAMP,'[]');
CREATE TABLE research_nodes(
 id TEXT PRIMARY KEY NOT NULL,
 level INTEGER NOT NULL CHECK(level BETWEEN 0 AND 3),
 parent TEXT, parent_level INTEGER GENERATED ALWAYS AS (level-1) STORED,
 name TEXT NOT NULL, norm TEXT NOT NULL, active INTEGER NOT NULL CHECK(active IN (0,1)),
 attrs TEXT NOT NULL CHECK(json_valid(attrs)),
 CHECK((level=0)=(parent IS NULL)), UNIQUE(id,level), UNIQUE(id,parent),
 FOREIGN KEY(parent,parent_level) REFERENCES research_nodes(id,level)
);
CREATE UNIQUE INDEX research_names ON research_nodes(ifnull(parent,''),norm);
CREATE TABLE research_state(
 paper INTEGER PRIMARY KEY REFERENCES papers ON DELETE CASCADE,
 mode TEXT NOT NULL CHECK(mode IN ('open','manual','legacy','hold','cleared','historic')),
 rev INTEGER NOT NULL DEFAULT 0,
 original TEXT, outbound INTEGER NOT NULL DEFAULT 0 CHECK(outbound BETWEEN 0 AND 3)
);
INSERT INTO research_state(paper,mode,original)
 SELECT id,CASE WHEN category_source='user' AND category_confirmed=1 AND category_id IS NULL THEN 'cleared'
 WHEN category_id IS NOT NULL THEN 'legacy'
 WHEN category_confirmed OR category_source='user' THEN 'hold'
 ELSE 'historic' END,
 json_array(category_id,category_source,category_confirmed,tags_confirmed,organization_version) FROM papers;
CREATE TRIGGER research_new AFTER INSERT ON papers BEGIN
 INSERT INTO research_state(paper,mode) VALUES(new.id,'open');
END;
CREATE TABLE research_links(
 paper INTEGER REFERENCES research_state ON DELETE CASCADE,
 topic TEXT NOT NULL, level INTEGER NOT NULL CHECK(level IN (1,2)),
 role TEXT NOT NULL CHECK(role IN ('core','related')), version INTEGER NOT NULL REFERENCES research_versions,
 PRIMARY KEY(paper,topic), FOREIGN KEY(topic,level) REFERENCES research_nodes(id,level)
);
CREATE UNIQUE INDEX one_core ON research_links(paper) WHERE role='core';
CREATE INDEX research_topic ON research_links(topic,paper);
CREATE TABLE research_terms(
 paper INTEGER NOT NULL, topic TEXT NOT NULL, term TEXT NOT NULL,
 level INTEGER NOT NULL DEFAULT 3 CHECK(level=3),
 PRIMARY KEY(paper,topic,term),
 FOREIGN KEY(paper,topic) REFERENCES research_links ON DELETE CASCADE,
 FOREIGN KEY(term,topic) REFERENCES research_nodes(id,parent),
 FOREIGN KEY(term,level) REFERENCES research_nodes(id,level)
);
CREATE INDEX research_term ON research_terms(term,paper);
CREATE TABLE research_exclusions(paper INTEGER REFERENCES research_state ON DELETE CASCADE,
 node TEXT REFERENCES research_nodes, PRIMARY KEY(paper,node));
CREATE TABLE research_facets(paper INTEGER REFERENCES research_state ON DELETE CASCADE,
 kind TEXT CHECK(kind IN ('method','theory','object','paper_type')), value TEXT NOT NULL,
 PRIMARY KEY(paper,kind,value));
CREATE TABLE research_events(paper INTEGER REFERENCES research_state ON DELETE CASCADE,
 rev INTEGER, before_json TEXT, after_json TEXT, created TEXT DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(paper,rev));
CREATE TABLE legacy_job_holds(job INTEGER PRIMARY KEY, prior TEXT NOT NULL, reason TEXT NOT NULL);
INSERT INTO legacy_job_holds SELECT id,status,CASE status WHEN 'running' THEN 'unknown' ELSE 'retired' END
 FROM jobs WHERE type='organize_paper' AND status IN ('running','queued','waiting_retry');
UPDATE jobs SET status='interrupted',error_code='REVIEW_INTERRUPTED' WHERE id IN (SELECT job FROM legacy_job_holds);
CREATE TABLE import_policy(batch INTEGER PRIMARY KEY REFERENCES import_batches ON DELETE CASCADE, outbound INTEGER NOT NULL CHECK(outbound BETWEEN 0 AND 3));
CREATE TABLE research_layout(id INTEGER PRIMARY KEY CHECK(id=1), data TEXT NOT NULL);
CREATE TABLE research_redirects(source TEXT PRIMARY KEY REFERENCES research_nodes,
 target TEXT REFERENCES research_nodes, version INTEGER REFERENCES research_versions DEFERRABLE INITIALLY DEFERRED);
