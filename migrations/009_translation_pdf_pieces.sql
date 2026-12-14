CREATE TABLE translation_pdf_pieces (
    unit_id INTEGER NOT NULL REFERENCES source_units(id) ON DELETE CASCADE,
    piece_key TEXT NOT NULL,
    result_json TEXT NOT NULL,
    PRIMARY KEY (unit_id, piece_key)
);
