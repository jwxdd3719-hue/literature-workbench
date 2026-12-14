import hashlib
import json
import os
import re
from pathlib import Path

import pymupdf
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db import connect, dump
from app.main import create_app
from app import chinese_pdfs
from app.pdf import translation_layout
from app.pdf.document import parse, parse_references
from app.pdf.layout import PANEL_LABELS
from app.procurement_reference_repair import PDF_SHA256, repair
from test_m1 import API, FIXTURES, await_batch, submit

OECD = "https://www.oecd-ilibrary.org/sites/18dc0c2d-en/index.html?itemId=/content/component/18dc0c2d-en"
SSRN = "https://doi.org/10.2139/ssrn.3867369"
EXPECTED = (
    "Dutta B, Ghosal S, Ray D", "Echenique F, Lee S, Shum M", "Fang X, Cho SH",
    "Hatfield JW, Kominers SD", "Hu B, Qi A", "Jackson M (2008)", "Jackson MO, Van den Nouweland A (2005)",
    "Jackson M, Wolinsky A (1996)", "Kalkanci B, Plambeck EL", "Kraft T,", "Latapy M, Magnien C",
    "Li C, Wan Z", "Lu G, Shang G", "MacArthur BD,", "Nguyen T, Subramanian V", "OECD (2021)",
    "Osadchiy N, Udenio M, Gaur V", "Ostrovsky M (2008)", "Page FH Jr, Wooders MH, Kamat S",
)


@pytest.fixture
def procurement_source():
    source = Path(os.environ.get("WORKBENCH_PROCUREMENT_PDF",
                                 FIXTURES / "chiong-qi-stability-of-procurement-networks.pdf"))
    if not source.is_file():
        pytest.skip("按 README 提供 Stability of Procurement Networks 原 PDF")
    assert hashlib.sha256(source.read_bytes()).hexdigest() == PDF_SHA256
    return source


def test_procurement_references_import_locations_and_links(tmp_path, procurement_source):
    root = tmp_path / "library"
    with TestClient(create_app(Settings(root, doi_enabled=False), desktop=True)) as client:
        batch = await_batch(client, submit(client, [(procurement_source.name, procurement_source.read_bytes())]))
        paper_id = batch["files"][0]["paper_id"]
        response = client.get(f"{API}/papers/{paper_id}/references")
        assert response.status_code == 200
        refs = response.json()["references"]
        fragment = client.get(f"/papers/{paper_id}/reference-fragment").text
    assert [row["ordinal"] for row in refs] == list(range(1, 60))
    assert len(re.findall(r'<li id="ref-\d+">', fragment)) == 59
    affected = refs[23:42]
    assert all(ref["raw_citation"].startswith(prefix) for ref, prefix in zip(affected, EXPECTED, strict=True))
    assert [len([row for row in refs if row["locations"][0]["page"] == page]) for page in (16, 17)] == [24, 35]
    assert {loc["page"] for loc in affected[0]["locations"]} == {16}
    assert len(affected[0]["locations"]) == 2
    assert all({loc["page"] for loc in row["locations"]} == {17} for row in affected[1:])
    assert all(row["parse_state"] == "ready" for row in refs)
    assert "J. Econom. Theory 122(2):143–164." in affected[0]["raw_citation"]
    assert "Princeton University Press, Princeton, NJ" in affected[5]["raw_citation"]
    assert "Westkamp A (2013)" in affected[3]["raw_citation"]
    assert "Accessed March 7, 2024" in affected[15]["raw_citation"]
    assert "Preprint, submitted June 22" in affected[16]["raw_citation"]
    assert affected[16]["raw_doi"] == SSRN.removeprefix("https://doi.org/")
    for row, href in ((affected[15], OECD), (affected[16], SSRN)):
        assert href in row["raw_citation"]
        assert {"text": href, "href": href} in row["citation_parts"]
        assert "".join(part["text"] for part in row["citation_parts"]) == row["raw_citation"]
        assert row["locations"][-1]["char_to"] == len(row["raw_citation"])
        assert f'href="{href}"' in fragment
    assert repair(root, paper_id, apply=True)["applied"] is False

    with connect(root) as db:
        paper = db.execute("SELECT * FROM papers WHERE id=?", (paper_id,)).fetchone()
        source = root / paper["pdf_relpath"]
        layout = translation_layout.plan(db, paper, source)
    assert any(placement.get("text") == "参考文献" for placement in layout["placements"])


def test_unnumbered_reference_continues_across_pages(tmp_path):
    source = tmp_path / "references.pdf"
    with pymupdf.open() as doc:
        first = doc.new_page()
        first.insert_text((60, 75), "A bibliography test document", fontsize=16)
        first.insert_text((60, 675), "References", fontname="hebo")
        first.insert_text((60, 706), "Example A (2023) An edited handbook.")
        first.insert_text((82, 720), "Volume 2 (Academic Press,")
        second = doc.new_page()
        second.insert_text((82, 65), "Cambridge, UK), pp. 1764–")
        second.insert_text((82, 79), "1768.")
        second.insert_text((60, 93), "Example B (2024) A second article.")
        second.insert_text((82, 107), "J. Testing 12(1):17–25.")
        doc.save(source)
    first, second = parse_references(source)
    assert [point["page"] for point in first["locations"]] == [1, 1, 2, 2]
    assert "Academic Press, Cambridge, UK), pp. 1764" in first["raw_citation"]
    assert first["raw_citation"].endswith("1768.")
    assert second["raw_citation"].startswith("Example B (2024)")


def test_procurement_translation_coverage_and_legacy_reuse(tmp_path, procurement_source):
    parsed = parse(procurement_source)
    abstract = next(unit for unit in parsed["units"] if unit["kind"] == "abstract")
    assert abstract["page_from"] == 2
    assert abstract["original_text"].startswith("Problem definition:")
    assert "Managerial implications" in abstract["original_text"]
    assert "Received:" not in abstract["original_text"] and "September 15" not in abstract["original_text"]
    assert "public procurement" in parsed["author_keywords"]
    body = [unit for unit in parsed["units"] if unit["kind"] == "body"]
    assert not any("Downloaded from informs.org" in unit["original_text"] for unit in body)
    assert not any(PANEL_LABELS.fullmatch(unit["original_text"]) for unit in body)
    assert not any(unit["page_from"] == 2 and "Khai Chiong" in unit["original_text"] for unit in body)
    introduction = next(unit for unit in body if unit["original_text"].startswith("Procurement traditionally"))
    assert introduction["page_from"] == 2
    assert {loc["page"] for loc in introduction["locations"]} == {2}
    assert all(loc["bbox"][2] < 292 for loc in introduction["locations"])
    assert any(unit["original_text"].startswith("Complementing the existing literature")
               for unit in body if unit["page_from"] == 2)

    root = tmp_path / "legacy"
    with TestClient(create_app(Settings(root, doi_enabled=False), desktop=True)) as client:
        paper = await_batch(client, submit(client, [(procurement_source.name, procurement_source.read_bytes())]))
        paper_id = paper["files"][0]["paper_id"]
    with connect(root) as db:
        db.execute("DELETE FROM source_units WHERE paper_id=? AND kind='abstract'", (paper_id,))
        watermark = db.execute("""SELECT page_no,block_no,bbox_json,raw_text FROM pdf_blocks
                                 WHERE paper_id=? AND page_no=2 AND raw_text LIKE 'Downloaded from informs.org%'""",
                              (paper_id,)).fetchone()
        assert watermark
        row = db.execute("SELECT * FROM source_units WHERE paper_id=? AND original_text LIKE 'Procurement traditionally%'",
                         (paper_id,)).fetchone()
        locations = json.loads(row["locations_json"]) + [
            {"page": watermark["page_no"], "block_no": watermark["block_no"], "bbox": json.loads(watermark["bbox_json"])}]
        db.execute("UPDATE source_units SET original_text=?,locations_json=? WHERE id=?",
                   (row["original_text"] + " " + watermark["raw_text"], dump(locations), row["id"]))
        saved = db.execute("""SELECT id FROM source_units WHERE paper_id=? AND kind='body' AND page_from=4 AND
                           length(original_text)>150 ORDER BY ordinal LIMIT 1""", (paper_id,)).fetchone()[0]
        db.execute("INSERT INTO translations(unit_id,text_zh,state) VALUES(?,'已保存的模型译文','ready')", (saved,))
        db.execute("INSERT INTO translation_revisions(unit_id,text_zh,source) VALUES(?,'已保存的人工校订','manual')", (saved,))
    chinese_pdfs.prepare(root, paper_id)
    with connect(root) as db:
        layout = chinese_pdfs.get_layout(db, paper_id)
        entries = {entry["id"]: entry for entry in layout["placements"] if "id" in entry}
        assert saved in entries and row["id"] in layout["preserve"] and row["id"] not in entries
        assert db.execute("SELECT text_zh FROM translations WHERE unit_id=?", (saved,)).fetchone()[0] == "已保存的模型译文"
        assert db.execute("SELECT text_zh FROM translation_revisions WHERE unit_id=?", (saved,)).fetchone()[0] == "已保存的人工校订"
        by_id = {unit["id"]: unit for unit in chinese_pdfs.coverage(db, paper_id)}
        assert all("Downloaded from informs.org" not in by_id[unit_id]["original_text"] for unit_id in entries)
        assert all(not PANEL_LABELS.fullmatch(by_id[unit_id]["original_text"]) for unit_id in entries)
        recovered = next(unit for unit in by_id.values() if unit["kind"] == "abstract")
        assert recovered["original_text"] == abstract["original_text"]
        slots = entries[recovered["id"]]["slots"]
        assert slots[0]["page"] == 2 and slots[0]["box"][0] > 185
        assert entries[recovered["id"]]["prefix"] == "摘要　"
        assert len(next(p for p in layout["placements"] if p["role"] == "keywords")["slots"]) == 1
        assert all(not any(min(box[0] for box in slot["lines"]) < 290
                           and max(box[2] for box in slot["lines"]) > 300 for slot in entry["slots"])
                   for entry in entries.values() if by_id[entry["id"]]["kind"] == "body"
                   and by_id[entry["id"]]["page_from"] == 2)


@pytest.mark.parametrize(("filename", "count"), (("pone.0339769.pdf", 49), ("1305.7077.pdf", 5)))
def test_numbered_reference_sequences(filename, count):
    path = FIXTURES / filename
    if not path.is_file():
        pytest.skip(f"按 README 提供已编号样本 {filename}")
    assert [ref["original_number"] for ref in parse_references(path)] == [str(i) for i in range(1, count + 1)]
