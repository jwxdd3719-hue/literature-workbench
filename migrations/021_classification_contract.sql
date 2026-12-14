-- Stop authorizations for the prior classification contract without dropping history or accounting.
DELETE FROM research_grants;
UPDATE research_queue SET auto_token=NULL WHERE auto_token IS NOT NULL;
UPDATE import_policy SET classify=0 WHERE classify<>0;
UPDATE research_quotes SET revoked=1 WHERE purpose='classify' AND revoked=0;
UPDATE research_calls SET state='unknown' WHERE state='sending'
 AND run IN (SELECT id FROM research_runs WHERE kind='classify');
UPDATE research_items SET state='unknown',reason='旧分类请求待核账' WHERE state='sending'
 AND run IN (SELECT id FROM research_runs WHERE kind='classify');
UPDATE research_items SET state='cancelled',reason='分类协议已更新，请重新预览' WHERE state='queued'
 AND run IN (SELECT id FROM research_runs WHERE kind='classify');
UPDATE research_runs SET revoked=1,status='cancelled',generation=generation+1,error='分类协议已更新'
 WHERE kind='classify' AND status IN ('queued','running','paused');
UPDATE research_suggestions SET status='stale',generation=generation+1
 WHERE origin='model' AND status IN ('pending','conflict','insufficient');

CREATE TRIGGER research_abstract_insert AFTER INSERT ON source_units WHEN new.kind='abstract'
BEGIN
 UPDATE research_state SET epoch=epoch+1 WHERE paper=new.paper_id;
END;

CREATE TRIGGER research_abstract_update AFTER UPDATE OF original_text,parse_state,kind,paper_id ON source_units
WHEN (old.kind='abstract' OR new.kind='abstract') AND
 (old.original_text IS NOT new.original_text OR old.parse_state IS NOT new.parse_state OR
  old.kind IS NOT new.kind OR old.paper_id IS NOT new.paper_id)
BEGIN
 UPDATE research_state SET epoch=epoch+1 WHERE paper IN (old.paper_id,new.paper_id);
END;

CREATE TRIGGER research_abstract_delete AFTER DELETE ON source_units WHEN old.kind='abstract'
BEGIN
 UPDATE research_state SET epoch=epoch+1 WHERE paper=old.paper_id;
END;
