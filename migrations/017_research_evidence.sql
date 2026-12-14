CREATE TABLE research_searches(id TEXT PRIMARY KEY, source TEXT NOT NULL, query TEXT NOT NULL, status TEXT NOT NULL,
 run INTEGER REFERENCES research_runs, day TEXT DEFAULT CURRENT_DATE, retry_after INTEGER DEFAULT 0, error TEXT);
CREATE TABLE research_evidence(id INTEGER PRIMARY KEY, identity TEXT NOT NULL UNIQUE, title TEXT NOT NULL, year INTEGER,
 author TEXT, venue TEXT, doi TEXT, verified TEXT DEFAULT '待核验', link TEXT, kind TEXT NOT NULL, day TEXT DEFAULT CURRENT_DATE);
CREATE TABLE research_hits(search TEXT REFERENCES research_searches, evidence INTEGER REFERENCES research_evidence,
 external_id TEXT, PRIMARY KEY(search,evidence));
CREATE TABLE research_cards(id INTEGER PRIMARY KEY, name TEXT NOT NULL, definition TEXT, status TEXT NOT NULL DEFAULT 'draft',
 origin TEXT NOT NULL, rev INTEGER DEFAULT 0, attrs TEXT DEFAULT '{}', created TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE research_claims(card INTEGER REFERENCES research_cards, evidence INTEGER REFERENCES research_evidence,
 claim TEXT NOT NULL, PRIMARY KEY(card,evidence,claim));
CREATE INDEX research_doi ON research_evidence(doi);
CREATE INDEX research_hits_by_evidence ON research_hits(evidence,search);
