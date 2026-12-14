import hashlib
import time
from pathlib import Path

import pymupdf
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.pdf.document import parse

FIXTURES = Path(__file__).resolve().parents[1] / "tmp" / "pdfs"
API = "/api/v1"


def pdf_bytes(lines, pages=None):
    with pymupdf.open() as doc:
        for content in pages or [lines]:
            page = doc.new_page()
            for x, y, text in content:
                page.insert_text((x, y), text, fontsize=11)
        return doc.tobytes()


def test_appendix_after_references_remains_in_the_body(tmp_path):
    example = tmp_path / "appendix.pdf"
    rows = [
        (60, "Appendix Boundary Example", 16, "hebo"),
        (120, "Abstract", 12, "hebo"),
        (145, "This paper studies where references end and supplemental content begins.", 10, "helv"),
        (190, "1 Introduction", 12, "hebo"),
        (215, "This paragraph belongs to the main body.", 10, "helv"),
        (265, "References", 12, "hebo"),
        (290, "Erin Example. 2020. An earlier research article.", 10, "helv"),
        (340, "A Datasets", 14, "hebo"),
        (365, "This paragraph describes the datasets.", 10, "helv"),
        (410, "B Settings", 12, "hebo"),
        (445, "B.1 Parameters", 11, "hebo"),
        (470, "This paragraph describes model parameters.", 10, "helv"),
    ]
    with pymupdf.open() as doc:
        page = doc.new_page()
        for y, text, size, font in rows:
            page.insert_text((72, y), text, fontsize=size, fontname=font)
        doc.save(example)

    parsed = parse(example)
    assert [ref["raw_citation"] for ref in parsed["references"]] == ["Erin Example. 2020. An earlier research article."]
    assert [section["title"] for section in parsed["sections"]][-3:] == ["A Datasets", "B Settings", "B.1 Parameters"]
    assert parsed["sections"][-1]["parent"] == parsed["sections"][-2]["ordinal"]
    assert any("describes model parameters" in unit["original_text"] for unit in parsed["units"] if unit["kind"] == "body")


def scan_version(data):
    with pymupdf.open(stream=data, filetype="pdf") as source, pymupdf.open() as scan:
        page = scan.new_page(width=source[0].rect.width, height=source[0].rect.height)
        page.insert_image(page.rect, pixmap=source[0].get_pixmap())
        return scan.tobytes()


def submit(client, items, key=None):
    headers = {"Idempotency-Key": key} if key else {}
    return client.post(API + "/import-batches", headers=headers,
                       files=[("files", (name, data, "application/pdf")) for name, data in items])


def await_batch(client, response):
    assert response.status_code == 202, response.text
    until = time.monotonic() + 25
    while time.monotonic() < until:
        status = client.get(response.json()["status_url"])
        assert status.status_code == 200, status.text
        if status.json()["state"] == "finished":
            return status.json()
        time.sleep(.05)
    pytest.fail(status.text)


def source_fixture():
    return pdf_bytes([
        (72, 75, "A controlled example of local document ingestion"),
        (72, 130, "The document contains enough readable English text to save."),
        (72, 145, "Additional discussion explains its verification procedure."),
    ])


@pytest.fixture
def real_papers():
    files = [FIXTURES / "D15-1166.pdf", FIXTURES / "P15-1001.pdf"]
    if not all(path.is_file() for path in files):
        pytest.skip("Download the public PDFs listed in README.md into tmp/pdfs.")
    return files


def test_m0_health_and_local_origin(tmp_path):
    with TestClient(create_app(Settings(tmp_path / "数据 目录", doi_enabled=False))) as client:
        assert client.get(API + "/health").json() == {
            "status": "ok", "storage_ready": True, "model_configured": False,
        }
        assert client.get("/papers").status_code == 200
        assert client.get("/import").status_code == 200
        assert client.get("/static/workbench.css").status_code == 200
        denied = client.post(API + "/import-batches", headers={"Origin": "https://example.org"})
        assert denied.status_code == 403
    assert (tmp_path / "数据 目录" / "library.sqlite3").exists()


def test_ac01_real_batch_pdf_page_and_restart(tmp_path, real_papers):
    data = [path.read_bytes() for path in real_papers]
    with pymupdf.open(stream=data[0], filetype="pdf") as doc:
        encrypted = doc.tobytes(encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="example", owner_pw="example-owner")
    settings = Settings(tmp_path / "本地 文献", doi_enabled=False)
    with TestClient(create_app(settings)) as client:
        batch = await_batch(client, submit(client, [
            (real_papers[0].name, data[0]), ("scan.pdf", scan_version(data[0])),
            (real_papers[1].name, data[1]), ("broken.pdf", b"%PDF-1.7\nbroken"),
            ("encrypted.pdf", encrypted),
        ]))
        assert batch["total"] == sum(batch["counts"].values()) == 5
        assert [row["state"] for row in batch["files"]][1::2] == ["failed", "failed"]
        assert batch["files"][1]["error"]["code"] == "OCR_REQUIRED"
        assert batch["files"][3]["error"]["code"] == "PDF_INVALID"
        assert batch["files"][4]["error"]["code"] == "PDF_ENCRYPTED"
        assert batch["counts"]["imported"] + batch["counts"]["imported_with_todos"] == 2
        paper_id = batch["files"][0]["paper_id"]
        assert len(client.get(API + "/papers").json()["items"]) == 2
        body = client.get(f"{API}/papers/{paper_id}/body").json()
        unit = next(unit for unit in body["items"] if unit["page_from"] == 1 and unit["page_to"] == 2
                    and unit["original_text"].startswith("In this work, we design"))
        assert "attention-based models" in unit["original_text"]
        assert {part["page"] for part in unit["locations"]} == {1, 2}
        detail = client.get(f"/papers/{paper_id}")
        assert detail.status_code == 200
        assert f'/papers/{paper_id}/pdf-view/2' in detail.text
        page = client.get(f"/papers/{paper_id}/pdf-view/2")
        assert page.status_code == 200 and "#page=2" in page.text
        rendered = client.get(f"{API}/papers/{paper_id}/pdf/pages/2")
        assert rendered.status_code == 200 and rendered.content.startswith(b"\x89PNG\r\n\x1a\n")
        with pymupdf.open(stream=data[0], filetype="pdf") as expected:
            assert rendered.content == expected[1].get_pixmap(dpi=150).tobytes("png")
        assert client.get(f"{API}/papers/{paper_id}/pdf/pages/11").status_code == 404
        ranged = client.get(f"{API}/papers/{paper_id}/pdf", headers={"Range": "bytes=0-31"})
        assert ranged.status_code == 206 and ranged.content == data[0][:32]
        formula = next(unit for unit in body["items"] if any(
            span.get("number") == "(1)" for span in unit["protected_spans"]
        ))
        result = client.get(f"{API}/papers/{paper_id}/body/{formula['id']}/formulas/0")
        assert result.status_code == 200 and result.content.startswith(b"\x89PNG")
    with TestClient(create_app(settings)) as client:
        pdf = client.get(f"{API}/papers/{paper_id}/pdf")
        assert hashlib.sha256(pdf.content).digest() == hashlib.sha256(data[0]).digest()
        assert client.get(f"{API}/papers/{paper_id}/body").json()["items"] == body["items"]


def test_ac02_duplicate_idempotency_and_twenty_file_boundary(tmp_path):
    data = source_fixture()
    with TestClient(create_app(Settings(tmp_path, doi_enabled=False))) as client:
        response = submit(client, [("original.pdf", data)] * 20, key="batch-1")
        batch = await_batch(client, response)
        assert batch["total"] == 20 and batch["counts"]["duplicate"] == 19
        first = batch["files"][0]["paper_id"]
        assert first
        assert submit(client, [("original.pdf", data)] * 20, key="batch-1").json() == response.json()
        assert submit(client, [("renamed.pdf", data)], key="batch-1").status_code == 409
        duplicate = await_batch(client, submit(client, [("renamed.pdf", data)]))["files"][0]
        assert duplicate["state"] == "duplicate" and duplicate["duplicate_paper_id"] == first
        assert submit(client, [("test.pdf", data)] * 21).status_code == 422
        assert client.get(API + "/papers").json()["total"] == 1


def test_ac03_and_ac05_reading_order_and_formula_from_actual_geometry(real_papers):
    paper = parse(real_papers[0])
    assert "Effective Approaches" in paper["title"]
    assert "attention-based" in paper["title"].lower()
    assert paper["sections"][0]["title"] == "1 Introduction"
    assert paper["sections"][1]["title"] == "2 Neural Machine Translation"
    assert any(section["title"] == "3 Attention-based Models" for section in paper["sections"])
    paragraphs = [unit for unit in paper["units"] if unit["kind"] == "body"]
    first = next(unit for unit in paragraphs if unit["original_text"].startswith("Neural Machine Translation (NMT) achieved"))
    right = first["original_text"]
    assert "NMT is often a large neural network" in right
    assert not any(unit["original_text"] in {"<eos>", "X", "Y", "Z"} for unit in paragraphs if unit["page_from"] == 1)
    cross = next(unit for unit in paragraphs if unit["original_text"].startswith("In this work, we design"))
    cross_index = paragraphs.index(cross)
    assert paragraphs.index(first) < cross_index
    assert cross["page_from"] == 1 and cross["page_to"] == 2
    formula = next(span for unit in paragraphs for span in unit["protected_spans"] if span.get("number") == "(1)")
    assert formula["page"] == 2 and 80 < formula["bbox"][0] < 120
    glyphs = [glyph for span in formula["spans"] for glyph in span["glyphs"]]
    assert any(glyph["char"] == "∑" for glyph in glyphs)
    assert any(glyph["char"] == "j" for glyph in glyphs)
    assert len({round(glyph["origin"][1]) for glyph in glyphs}) > 2
    alternate = parse(real_papers[1])
    assert alternate["sections"][0]["title"] == "1 Introduction"
    assert alternate["sections"][1]["title"] == "2 Neural Machine Translation and Limited Vocabulary Problem"


def test_ac05_truncated_equation_keeps_position(tmp_path):
    content = source_fixture()
    with pymupdf.open(stream=content, filetype="pdf") as doc:
        page = doc[0]
        page.insert_text((155, 200), "q = (x +", fontsize=11)
        page.insert_text((476, 200), "(7)", fontsize=11)
        pdf = tmp_path / "truncated.pdf"
        doc.save(pdf)
    units = parse(pdf)["units"]
    unit = next(unit for unit in units if any(span.get("number") == "(7)" for span in unit["protected_spans"]))
    assert "FORMULA_TRUNCATED" in unit["issues"]
    assert unit["page_from"] == unit["page_to"] == 1
    assert unit["locations"]


def test_arxiv_sidebar_title_and_abstract_boundary():
    path = FIXTURES / "1305.7077.pdf"
    if not path.is_file():
        pytest.skip("按 README 下载真实 arXiv 页边编号样例")
    paper = parse(path)
    assert paper["title"] == "A short proof of The Fundamental Theorem of Algebra"
    assert paper["authors"] == ["Tord Sjödin"] and paper["year"] == 2013
    assert paper["sections"][0]["title"] == "1 Introduction."
    abstract = next(unit for unit in paper["units"] if unit["kind"] == "abstract")
    body = next(unit for unit in paper["units"] if unit["kind"] == "body")
    assert abstract["original_text"].endswith("version of this proof.") and abstract["page_to"] == 1
    assert body["original_text"].startswith("The Fundamental Theorem of Algebra")
    assert "minimum point" in paper["author_keywords"]
    assert any(block["role"] == "margin" and block["raw_text"].startswith("arXiv:") for block in paper["blocks"])


def test_real_hanging_bullets_keep_wrapped_words_and_locations_together():
    path = FIXTURES / "I17-5004.pdf"
    if not path.is_file():
        pytest.skip("按 README 下载含换行列表的论文样例")
    body = [unit for unit in parse(path)["units"] if unit["kind"] == "body"]
    regularization = next(unit for unit in body if unit["original_text"].startswith("• Regularization"))
    beam = next(unit for unit in body if unit["original_text"].startswith("• Beam search"))
    assert regularization["original_text"].endswith("hyperparameter tuning to improve results.")
    assert beam["original_text"] == "• Beam search, model averaging and ensembling."
    assert beam["page_from"] == beam["page_to"] == 2 and len(beam["locations"]) == 2
    assert not any(unit["original_text"] == "sembling." for unit in body)
    assert any("ML-NMT" in unit["original_text"] for unit in body)
    label = next(unit for unit in body if unit["original_text"].startswith("4. Recent Developments"))
    following = body[body.index(label) + 1]
    assert label["original_text"] == "4. Recent Developments ( 45 min)"
    assert following["original_text"].startswith("The objective of this part of the tutorial")
    assert following["section"] == label["section"] and following["page_from"] == label["page_from"] == 2
