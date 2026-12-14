CREATE TABLE research_mapping_batches (
    review INTEGER PRIMARY KEY REFERENCES research_reviews(id),
    public_id TEXT NOT NULL UNIQUE,
    location TEXT NOT NULL,
    scheme INTEGER NOT NULL REFERENCES research_versions(id),
    category INTEGER NOT NULL REFERENCES categories(id),
    topic TEXT NOT NULL REFERENCES research_nodes(id),
    phase TEXT NOT NULL DEFAULT 'apply' CHECK(phase IN ('apply','undo','undone')),
    cursor INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE research_mapping_items (
    batch INTEGER NOT NULL REFERENCES research_mapping_batches(review),
    paper INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
    revision INTEGER NOT NULL,
    epoch INTEGER NOT NULL,
    outcome TEXT NOT NULL DEFAULT 'pending'
      CHECK(outcome IN ('pending','applied','conflict','failed','cancelled','reversed','kept','undo-failed')),
    reason TEXT,
    PRIMARY KEY(batch,paper)
);
CREATE INDEX research_mapping_work ON research_mapping_items(batch,outcome,paper);
