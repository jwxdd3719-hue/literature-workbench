-- Preserve historical decisions and reservations, while retiring legacy authorization.
UPDATE research_calibration SET enabled=0, frozen=1;
DELETE FROM research_grants;
UPDATE research_quotes SET revoked=1 WHERE revoked=0;
UPDATE import_policy SET classify=0 WHERE classify<>0;
UPDATE research_queue SET auto_token=NULL WHERE auto_token IS NOT NULL;

UPDATE research_calls SET state='unknown' WHERE state='sending';
UPDATE research_items SET state='unknown', reason='旧请求中断，待核账'
 WHERE state='sending';
UPDATE research_items SET state='cancelled', reason='旧协议已停用，请重新预览'
 WHERE state='queued';
UPDATE research_searches SET status='unknown', error='旧请求中断，未自动重试'
 WHERE status='sending';
UPDATE research_runs SET status='cancelled', revoked=1, generation=generation+1,
 error='旧协议已停用，请重新预览；已发请求保留待核账'
 WHERE status IN ('queued','running','paused');
UPDATE research_suggestions SET status='stale', generation=generation+1
 WHERE origin='model' AND status IN ('pending','insufficient','conflict');

CREATE TRIGGER research_manual_review_only BEFORE INSERT ON research_reviews
 WHEN NEW.action='auto'
 BEGIN SELECT RAISE(ABORT,'Automatic research assignment is retired'); END;

CREATE TRIGGER research_manual_state_update BEFORE UPDATE OF automatic ON research_state
 WHEN NEW.automatic<>0 AND NEW.automatic IS NOT OLD.automatic
 BEGIN SELECT RAISE(ABORT,'Automatic research assignment is retired'); END;

CREATE TRIGGER research_manual_state_insert BEFORE INSERT ON research_state
 WHEN NEW.automatic<>0
 BEGIN SELECT RAISE(ABORT,'Automatic research assignment is retired'); END;

CREATE TABLE research_exchange_nodes (
 source TEXT NOT NULL,
 exchange_id TEXT NOT NULL,
 node TEXT NOT NULL REFERENCES research_nodes,
 baseline TEXT NOT NULL,
 source_version INTEGER NOT NULL,
 PRIMARY KEY(source,exchange_id),
 UNIQUE(source,node)
);

ALTER TABLE research_reviews ADD COLUMN request_digest TEXT;
