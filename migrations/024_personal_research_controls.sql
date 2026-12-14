ALTER TABLE research_preferences ADD COLUMN anchor_day INTEGER CHECK(anchor_day BETWEEN 1 AND 31);
ALTER TABLE research_preferences ADD COLUMN cycle_due TEXT;
UPDATE research_preferences SET cycle_due=due,anchor_day=CAST(strftime('%d',due) AS INTEGER) WHERE months>0 AND due IS NOT NULL;

CREATE TABLE research_tree_order (
    node TEXT PRIMARY KEY REFERENCES research_nodes(id) ON DELETE CASCADE,
    position INTEGER NOT NULL CHECK(position>=0)
);

DROP TRIGGER research_case_change;
CREATE TRIGGER research_case_change AFTER UPDATE OF rev,epoch ON research_state
 WHEN EXISTS(SELECT 1 FROM research_examples WHERE paper=new.paper AND enabled=1)
 BEGIN
 UPDATE research_examples SET enabled=0 WHERE paper=new.paper;
 UPDATE research_preferences SET case_epoch=case_epoch+1;
 UPDATE research_suggestions SET status='stale',generation=generation+1
 WHERE origin='case' AND status IN ('pending','insufficient','conflict')
 AND (json_extract(result,'$.case_source')=new.paper OR json_extract(result,'$.reason') LIKE '人工案例 #'||new.paper||' · %');
END;
