CREATE TABLE research_review_plans (
    id TEXT PRIMARY KEY,
    location TEXT NOT NULL,
    scheme INTEGER NOT NULL REFERENCES research_versions(id),
    decision TEXT NOT NULL,
    targets TEXT NOT NULL,
    expires INTEGER NOT NULL
);
CREATE INDEX research_review_plan_expiry ON research_review_plans(expires);

CREATE TABLE research_target_refusals (
    paper INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
    target TEXT NOT NULL,
    label TEXT NOT NULL,
    batch INTEGER REFERENCES research_reviews(id),
    PRIMARY KEY(paper,target)
);
CREATE TABLE research_target_refusal_events (
    id INTEGER PRIMARY KEY,
    paper INTEGER NOT NULL,
    target TEXT NOT NULL,
    action TEXT NOT NULL CHECK(action IN ('reject','reconsider')),
    created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE research_budgets (
    currency TEXT PRIMARY KEY,
    monthly INTEGER NOT NULL CHECK(monthly>0),
    requests INTEGER NOT NULL CHECK(requests>0)
);
