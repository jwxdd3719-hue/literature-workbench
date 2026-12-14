CREATE TABLE tex_tasks (
    id INTEGER PRIMARY KEY,
    paper_id INTEGER NOT NULL UNIQUE REFERENCES papers(id) ON DELETE CASCADE,
    source_sha256 TEXT NOT NULL,
    plan_json TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'preview',
    started INTEGER NOT NULL DEFAULT 0,
    error_code TEXT,
    translation_binding TEXT,
    review_binding TEXT,
    input_rate REAL,
    output_rate REAL,
    cost_limit REAL,
    draft_version TEXT,
    published_version TEXT,
    hold_queue INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX tex_tasks_queue ON tex_tasks(state, id);

CREATE TABLE tex_items (
    task_id INTEGER NOT NULL REFERENCES tex_tasks(id) ON DELETE CASCADE,
    item_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    revision INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    PRIMARY KEY (task_id, item_id)
);
CREATE UNIQUE INDEX tex_items_order ON tex_items(task_id, ordinal);

CREATE TABLE tex_partial_fragments (
    task_id INTEGER NOT NULL,
    item_id TEXT NOT NULL,
    part INTEGER NOT NULL,
    source_digest TEXT NOT NULL,
    tex TEXT NOT NULL,
    PRIMARY KEY (task_id, item_id, part),
    FOREIGN KEY (task_id, item_id) REFERENCES tex_items(task_id, item_id) ON DELETE CASCADE
);

CREATE TABLE tex_revisions (
    task_id INTEGER NOT NULL,
    item_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    tex TEXT NOT NULL,
    origin TEXT NOT NULL,
    old_unit_id INTEGER REFERENCES source_units(id) ON DELETE SET NULL,
    old_revision_id INTEGER REFERENCES translation_revisions(id) ON DELETE SET NULL,
    binding_json TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    PRIMARY KEY (task_id, item_id, revision),
    FOREIGN KEY (task_id, item_id) REFERENCES tex_items(task_id, item_id) ON DELETE CASCADE
);

CREATE TABLE tex_operations (
    id INTEGER PRIMARY KEY,
    task_id INTEGER NOT NULL REFERENCES tex_tasks(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    remaining_json TEXT NOT NULL,
    override_binding TEXT,
    state TEXT NOT NULL DEFAULT 'queued',
    dispatch_state TEXT,
    auto_review INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX tex_operations_queue ON tex_operations(task_id, state, id);

CREATE TABLE tex_issues (
    id INTEGER PRIMARY KEY,
    task_id INTEGER NOT NULL REFERENCES tex_tasks(id) ON DELETE CASCADE,
    item_id TEXT NOT NULL DEFAULT '',
    origin TEXT NOT NULL,
    code TEXT NOT NULL,
    page INTEGER,
    message TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    confirmed INTEGER NOT NULL DEFAULT 0,
    UNIQUE (task_id, item_id, origin, code)
);

CREATE TABLE tex_usage (
    id INTEGER PRIMARY KEY,
    task_id INTEGER NOT NULL REFERENCES tex_tasks(id) ON DELETE CASCADE,
    operation_id INTEGER NOT NULL REFERENCES tex_operations(id) ON DELETE CASCADE,
    phase TEXT NOT NULL,
    binding_json TEXT NOT NULL,
    scope_json TEXT NOT NULL,
    part INTEGER,
    source TEXT NOT NULL DEFAULT 'unknown' CHECK(source IN ('api','estimate','unknown')),
    input_tokens INTEGER,
    output_tokens INTEGER,
    total_tokens INTEGER,
    reserved_input INTEGER NOT NULL,
    reserved_output INTEGER NOT NULL,
    price_input REAL,
    price_output REAL,
    finish_reason TEXT,
    error_code TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX tex_usage_task ON tex_usage(task_id, id);
