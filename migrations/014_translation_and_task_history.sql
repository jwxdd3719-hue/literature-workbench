-- Removal affects task-list visibility only. Keep every business row and artifact.
CREATE TABLE task_trash (
    source TEXT NOT NULL CHECK(source IN ('job','agent','audit','tex')),
    record_id INTEGER NOT NULL,
    removed_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    PRIMARY KEY(source,record_id)
);
CREATE TRIGGER show_new_tex_work AFTER UPDATE OF state ON tex_tasks WHEN OLD.state <> NEW.state
BEGIN DELETE FROM task_trash WHERE source='tex' AND record_id=NEW.id; END;
CREATE TRIGGER show_new_audit_work AFTER UPDATE OF state ON ref_runs WHEN OLD.state <> NEW.state
BEGIN DELETE FROM task_trash WHERE source='audit' AND record_id=NEW.id; END;
CREATE TRIGGER show_new_job_work AFTER UPDATE OF status,control ON jobs
WHEN OLD.status <> NEW.status OR OLD.control IS NOT NEW.control
BEGIN DELETE FROM task_trash WHERE source='job' AND record_id=NEW.id; END;
CREATE TRIGGER show_new_agent_work AFTER UPDATE OF state,control ON agent_tasks
WHEN OLD.state <> NEW.state OR OLD.control IS NOT NEW.control
BEGIN DELETE FROM task_trash WHERE source='agent' AND record_id=NEW.id; END;

-- Only validated PDFs that were actually readable are entered in this history.
CREATE TABLE translated_pdfs (
    task_id INTEGER NOT NULL REFERENCES tex_tasks(id) ON DELETE CASCADE,
    version TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(task_id,version)
);
-- Hold new text apart from the current revision until the whole PDF is usable.
CREATE TABLE retranslation_items (
    task_id INTEGER NOT NULL,
    item_id TEXT NOT NULL,
    base_revision INTEGER NOT NULL,
    operation_id INTEGER NOT NULL REFERENCES tex_operations(id) ON DELETE CASCADE,
    compile_id INTEGER NOT NULL REFERENCES tex_operations(id) ON DELETE CASCADE,
    tex TEXT,
    PRIMARY KEY(task_id,item_id),
    FOREIGN KEY(task_id,item_id) REFERENCES tex_items(task_id,item_id) ON DELETE CASCADE
);
CREATE INDEX retranslation_compile ON retranslation_items(compile_id);
