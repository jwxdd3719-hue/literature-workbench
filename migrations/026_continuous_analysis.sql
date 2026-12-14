ALTER TABLE research_grants ADD COLUMN continuous INTEGER NOT NULL DEFAULT 0;
ALTER TABLE research_grants ADD COLUMN last_error TEXT;
ALTER TABLE import_policy ADD COLUMN auto_token TEXT;
CREATE INDEX research_queue_auto ON research_queue(auto_token,paper) WHERE auto_token IS NOT NULL;
CREATE INDEX research_item_paper ON research_items(paper,state);
CREATE TRIGGER research_auto_archive AFTER UPDATE OF archived_at ON papers
 WHEN new.archived_at IS NOT NULL BEGIN
 UPDATE research_queue SET auto_token=NULL WHERE paper=new.id;
END;
