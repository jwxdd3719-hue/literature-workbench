CREATE TABLE paper_insights(
 task INTEGER PRIMARY KEY REFERENCES tex_tasks(id) ON DELETE CASCADE,
 fingerprint TEXT NOT NULL, material TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1);
CREATE TABLE whole_runs(
 op INTEGER PRIMARY KEY REFERENCES tex_operations(id) ON DELETE CASCADE,
 task INTEGER NOT NULL REFERENCES tex_tasks(id) ON DELETE CASCADE,
 authorization TEXT UNIQUE NOT NULL, contract TEXT NOT NULL, snapshot TEXT,
 sent INTEGER NOT NULL DEFAULT 0 CHECK(sent IN (0,1)), started REAL,
 state TEXT NOT NULL DEFAULT 'queued', answer TEXT, draft TEXT, final TEXT, revision INTEGER DEFAULT 0,
 compiler INTEGER, failure TEXT);
CREATE INDEX whole_task ON whole_runs(task,op);
CREATE TABLE whole_decisions(
 op INTEGER NOT NULL REFERENCES whole_runs(op) ON DELETE CASCADE, ordinal INTEGER NOT NULL,
 item TEXT NOT NULL, initial TEXT NOT NULL, candidate TEXT, status TEXT NOT NULL,
 category TEXT, reason TEXT, risk TEXT, fault TEXT, decision TEXT, manual TEXT,
 PRIMARY KEY(op,item), UNIQUE(op,ordinal));
