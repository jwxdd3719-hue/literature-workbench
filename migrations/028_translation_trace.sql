CREATE TABLE translation_events (
 seq INTEGER PRIMARY KEY, run TEXT NOT NULL, task INTEGER NOT NULL REFERENCES tex_tasks(id) ON DELETE CASCADE,
 operation INTEGER NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL);
CREATE INDEX trace_run ON translation_events(run,seq);
CREATE INDEX trace_task ON translation_events(task,operation,seq);
ALTER TABLE tex_operations ADD COLUMN recovery_mode TEXT;
ALTER TABLE retranslation_items ADD COLUMN edits INTEGER NOT NULL DEFAULT 0;
ALTER TABLE tex_tasks ADD COLUMN retain_once INTEGER NOT NULL DEFAULT 0;
CREATE TABLE translation_pending(run TEXT PRIMARY KEY, seq INTEGER REFERENCES translation_events(seq) ON DELETE CASCADE);
CREATE TRIGGER trace_pending AFTER INSERT ON translation_events BEGIN
    INSERT INTO translation_pending(run,seq) VALUES(NEW.run,NEW.seq)
    ON CONFLICT(run) DO UPDATE SET seq=excluded.seq;
END;
