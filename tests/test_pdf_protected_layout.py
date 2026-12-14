import hashlib
import json
from zipfile import ZipFile

import pymupdf
import pytest
from fastapi.testclient import TestClient

from app import chinese_pdfs, desktop_backup
from app.body_text import mask
from app.config import ROOT, Settings
from app.db import connect
from app.main import create_app
from app.pdf import document
from test_m3 import import_pdf


@pytest.fixture
def welfare_pdf():
    source = ROOT / "tmp/pdfs/network-welfare.pdf"
    if not source.is_file():
        pytest.skip("需要 Zotero 试译样本 network-welfare.pdf")
    return source


def test_page_seven_inline_fractions_have_individual_protected_tokens(welfare_pdf):
    units = [unit for unit in document.parse(welfare_pdf)["units"] if unit["page_from"] == 7]
    unit = next(unit for unit in units if "expected size of the connected component of agent c after" in unit["original_text"])
    fractions = [span for span in unit["protected_spans"] if span["kind"] == "inline_fraction"]
    assert [span["fraction"]["denominator"] for span in fractions[:2]] == ["2", "2"]
    protected = mask(unit["original_text"], unit["protected_spans"])
    atoms = [marker for marker, parts in protected.markers.items() if any("fraction" in part for part in parts)]
    assert len(atoms) == len(fractions)
    assert not any(unit["original_text"].startswith(("2 ≥|L|", "2 . This holds")) for unit in units)


def test_page_seven_captionless_value_table_stays_outside_prose(welfare_pdf, tmp_path):
    with TestClient(create_app(Settings(tmp_path, doi_enabled=False))) as client:
        ident = import_pdf(client, welfare_pdf)
    chinese_pdfs.prepare(tmp_path, ident)
    with connect(tmp_path) as db:
        layout = chinese_pdfs.get_layout(db, ident)
        texts = [row[0] for row in db.execute("SELECT original_text FROM source_units WHERE paper_id=? AND page_from=7",
                                              (ident,))]
    assert any(box[0] < 360 < box[2] and box[1] < 303 < box[3] for box in layout["tables"][6])
    assert not any("otherwise f(i)" in text or text.strip() == "0" for text in texts)


def compact_geometry_pdf(path):
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=420, height=560)
        font = "tiro"
        page.insert_text((42, 54), "Compact Source Structures", fontsize=20)
        page.insert_text((42, 78), "Casey Example")
        page.insert_text((42, 109), "1 Introduction", fontname="hebo", fontsize=13)
        leading = "An inline fraction gives the proof its value "
        page.insert_text((42, 142), leading, fontname=font, fontsize=11)
        left = 42 + pymupdf.get_text_length(leading, fontname=font, fontsize=11)
        page.insert_text((left + 3, 138), "x", fontname=font, fontsize=7)
        page.draw_line((left, 139.6), (left + 10, 139.6), width=.45)
        page.insert_text((left + 3, 146), "2", fontname=font, fontsize=7)
        page.insert_text((left + 12, 142), " and stays in this sentence.", fontname=font, fontsize=11)
        page.insert_text((42, 169), "The following case distinctions are used in the proof.", fontname=font)
        page.draw_line((60, 205), (265, 205), width=.45)
        for col in (108, 155, 202):
            page.draw_line((col, 193), (col, 217), width=.45)
        for x, upper, lower in zip((72, 122, 168, 218), ("i", "1", "7", "otherwise"), ("f(i)", "2", "3", "0")):
            page.insert_text((x, 201), upper, fontname=font, fontsize=9)
            page.insert_text((x, 215), lower, fontname=font, fontsize=9)
        page.insert_text((42, 247), "The remaining paragraph describes the proof result.", fontname=font)
        pdf.save(path)
    return path


def test_source_fraction_and_table_remain_separate_for_translation(tmp_path):
    source = compact_geometry_pdf(tmp_path / "source.pdf")
    root = tmp_path / "library"
    with TestClient(create_app(Settings(root, doi_enabled=False))) as client:
        ident = import_pdf(client, source)
    chinese_pdfs.prepare(root, ident)
    with connect(root) as db:
        layout = chinese_pdfs.get_layout(db, ident)
        assert len(layout["tables"][0]) == 1
        unit = db.execute("SELECT * FROM source_units WHERE paper_id=? AND original_text LIKE 'An inline%'", (ident,)).fetchone()
        protected = mask(unit["original_text"], json.loads(unit["protected_spans_json"]))
        marker = next(marker for marker, parts in protected.markers.items() if any("fraction" in part for part in parts))
        fraction = protected.markers[marker][0]["fraction"]
        translated, _ = protected.restore(protected.text, "公式如下。" + marker + "，其余内容已保存。")
        assert fraction["denominator"] == "2"
        assert sum("fraction" in part for part in translated) == 1
        assert any(entry.get("id") == unit["id"] for entry in layout["placements"])
        assert not any("otherwise" in entry.get("text", "") for entry in layout["placements"])


def test_source_layout_refresh_keeps_archived_pdf_and_saved_text(tmp_path):
    source = compact_geometry_pdf(tmp_path / "source.pdf")
    root = tmp_path / "library"
    with TestClient(create_app(Settings(root, doi_enabled=False))) as client:
        ident = import_pdf(client, source)
    chinese_pdfs.prepare(root, ident)
    key = "f" * 24
    previous = chinese_pdfs.artifact(root, ident, key)
    previous.parent.mkdir(parents=True)
    previous.write_bytes(source.read_bytes())
    digest = hashlib.sha256(previous.read_bytes()).hexdigest()
    with connect(root) as db:
        db.execute("UPDATE papers SET title_zh='结构样例' WHERE id=?", (ident,))
        db.execute("""INSERT INTO translations(unit_id,text_zh,state)
                      SELECT id,'旧的已保存译文','ready' FROM source_units WHERE paper_id=?""", (ident,))
        db.execute("""INSERT INTO translation_revisions(unit_id,text_zh,source)
                      SELECT min(id),'保留人工校订','manual' FROM source_units WHERE paper_id=?""", (ident,))
        db.execute("UPDATE chinese_pdfs SET artifact_key=?,layout_json=json_set(layout_json,'$.format',4)", (key,))
        translations = [tuple(row) for row in db.execute("SELECT * FROM translations ORDER BY unit_id")]
        revisions = [tuple(row) for row in db.execute("SELECT * FROM translation_revisions ORDER BY id")]

    chinese_pdfs.prepare(root, ident)
    assert hashlib.sha256(previous.read_bytes()).hexdigest() == digest
    unindexed = chinese_pdfs.artifact(root, ident, "b" * 24)
    unindexed.write_bytes(source.read_bytes())
    backup = tmp_path / "archived.zip"
    desktop_backup.create(root, backup)
    with ZipFile(backup) as archive:
        for path in previous, unindexed:
            assert archive.read("library/" + path.relative_to(root).as_posix()) == path.read_bytes()
    with connect(root) as db:
        assert db.execute("SELECT artifact_key FROM chinese_pdfs").fetchone()[0] == key
        assert translations == [tuple(row) for row in db.execute("SELECT * FROM translations ORDER BY unit_id")]
        assert revisions == [tuple(row) for row in db.execute("SELECT * FROM translation_revisions ORDER BY id")]
