CREATE TABLE note_edits (
    paper_id INTEGER PRIMARY KEY REFERENCES papers(id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    fields TEXT NOT NULL CHECK(json_valid(fields))
);
UPDATE note_items SET state='ready' WHERE state='needs_review';
UPDATE translations SET state='ready' WHERE state='needs_review'
    AND unit_id IN (SELECT id FROM source_units WHERE kind='abstract') AND text_zh IS NOT NULL;
