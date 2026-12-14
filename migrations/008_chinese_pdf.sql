ALTER TABLE source_units ADD COLUMN pdf_role TEXT;

CREATE TABLE chinese_pdfs (
    paper_id INTEGER PRIMARY KEY REFERENCES papers(id) ON DELETE CASCADE,
    layout_json TEXT NOT NULL,
    artifact_key TEXT
);

CREATE TABLE translation_source_notes (
    unit_id INTEGER PRIMARY KEY REFERENCES source_units(id) ON DELETE CASCADE,
    notes_json TEXT NOT NULL
);
