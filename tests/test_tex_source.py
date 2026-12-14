import json
import os
import shutil
import subprocess
from pathlib import Path
from zipfile import ZipFile

import pymupdf
import pytest

from app.pdf import tex_quality, tex_source, tex_writer
from test_procurement_references import OECD, SSRN, procurement_source


@pytest.fixture
def procurement_plan(tmp_path, procurement_source):
    source = tmp_path / "sample-copy.pdf"
    shutil.copyfile(procurement_source, source)
    return source, tex_source.plan(source)


def fake_fragments(plan):
    return {item["id"]: "中文模拟译文 " + " ".join(item["markers"])
            for item in plan["items"] if item["translate"]}


def test_procurement_tex_preview_orders_content_and_preserves_structures(procurement_plan):
    source, plan = procurement_plan
    items = plan["items"]
    by_id = {item["id"]: item for item in items}
    assert len(by_id) == len(items)
    assert list(by_id) == [item["id"] for item in tex_source.plan(source)["items"]]
    assert plan["authors"] == ["Khai Chiong", "Anyan Qi"]
    abstract = next(item for item in items if item["kind"] == "abstract")
    assert abstract["page"] == 2
    assert abstract["source"].startswith("Problem definition:")
    assert "Managerial implications" in abstract["source"]
    assert not any(term in abstract["source"] for term in ("Received:", "September 15", "Downloaded from"))
    body = [item for item in items if item["kind"] == "body" and 2 <= item["page"] <= 8]
    assert body[0]["source"].startswith("Procurement traditionally")
    assert all(l["bbox"][2] < 292 for l in body[0]["locations"])
    assert not any(term in item["source"] for item in body
                   for term in ("Chiong and Qi:", "Khai Chiong", "Downloaded from informs.org"))
    assert next(i for i in body if i["source"].startswith("Finally, we illustrate"))["page"] == 3
    p8_headings = [i for i in items if i["page"] == 8 and i["kind"] == "heading"]
    assert [i["source"] for i in p8_headings] == [
        "4.1. Necessary Condition", "4.1.1. Intuition and Overview for the Proof of Necessity", "4.2. Sufficient Condition",
    ]
    assert next(i for i in body if i["source"].startswith("The network g depicted in Figure 2"))["subsection"] == (
        p8_headings[1]["subsection"]
    )
    assert [i["number"] for i in items if i["page"] == 8 and i["kind"] == "figure" and i.get("asset")] == ["2", "3", "4"]
    assert not any(i["source"] in {"(a)", "(b)"} for i in body)
    figures = {item["number"]: item["asset"]["bbox"] for item in items if item["kind"] == "figure"}
    assert figures["6"][2] > 480 and figures["6"][3] > 166
    assert figures["11"][3] > 721
    with pymupdf.open(source) as original:
        assert tex_source.figure_boxes(original[9])["6"] == figures["6"]
        assert tex_source.figure_boxes(original[12])["11"] == figures["11"]
    neighborhood = next(item for item in body if item["source"].startswith("Definition 3.6"))
    assert "consists of all agents" in neighborhood["source"]
    markers = [tex_writer.marker_tex(parts) for parts in neighborhood["markers"].values()]
    assert sum(r"N^{k}_{i}" in marker for marker in markers) == 2
    displays = [item for item in items if item.get("source_formula_box")]
    assert [(item["page"], item["kind"]) for item in displays] == [(9, "formula"), (12, "formula")]
    assert displays[0]["source"].startswith("number of links")
    assert displays[1]["source"].startswith("∑")
    assert displays[1]["source_formula_box"][1] > 475
    assert all("number of possible links" in item["source"] for item in displays)
    equation = next(i for i in items if i.get("formula", {}).get("number") == "(1)")
    assert equation["page"] == 14
    assert tex_writer.formula_tex(equation) == (
        r"\begin{equation}\log Y_{i,t+1}-\log Y_{i,t}=\rho \mathit{Instability}_{i,t}+"
        r"\alpha _{i}+\alpha _{t}+\varepsilon _{i,t}.\tag{1}\end{equation}"
    )
    tables = [i for i in items if i["kind"] == "table"]
    assert [(i["page"], i["number"], len(i["table"]["rows"]), len(i["table"]["rows"][0]))
            for i in tables] == [(13, "1", 5, 2), (14, "2", 10, 2), (15, "3", 10, 9), (16, "4", 10, 9)]
    assert "Tuscany, Italy" in tables[0]["table"]["rows"][2][1]
    assert tables[2]["table"]["rows"][4][1:4] == ["0.279*", "0.016", "0.263*"]
    assert tables[3]["table"]["rows"][4][4:6] == ["11.831***", "5.541***"]
    for table in tables:
        assert all(by_id[key]["table_id"] == table["id"] and by_id[key]["page"] == table["page"]
                   for row in table["table"]["cell_ids"] for key in row if key)
    references = plan["references"]
    assert [ref["ordinal"] for ref in references] == list(range(1, 60))
    assert [sum(ref["locations"][0]["page"] == page for ref in references) for page in (16, 17)] == [24, 35]
    assert {OECD, SSRN} <= {part.get("href") for ref in references for part in ref["parts"]}


def test_tex_fragment_preserves_marker_and_rejects_document_commands():
    item = {"kind": "body", "markers": {"[[LW0001]]": [{"text": "15 kg", "script": None}]}}
    assert tex_writer.validate_fragment(item, r"\textbf{数值} [[LW0001]]⟪15 kg⟫ &") == (
        r"\textbf{数值} [[LW0001]] \&"
    )
    assert tex_writer.reuse_fragment(item, "记录为 15 kg。") == "记录为 [[LW0001]]。"
    for fragment in (r"\input{other} 中文 [[LW0001]]", "漏译", "重复 [[LW0001]] [[LW0001]]",
                     r"\textbf{括号未闭合 [[LW0001]]"):
        with pytest.raises(ValueError):
            tex_writer.validate_fragment(item, fragment)
    formula = {"kind": "formula", "formula": {"number": "(1)"}, "source": "x"}
    assert tex_writer.formula_tex(formula, r"y_{i+1}=\frac{x}{2}") == (
        r"\begin{equation}y_{i+1}=\frac{x}{2}\tag{1}\end{equation}"
    )
    with pytest.raises(ValueError):
        tex_writer.validate_fragment(formula, r"\frac{x}{2}\tag{2}")


def test_exact_duplicate_notation_hints_are_removed():
    item = {"kind": "body", "markers": {
        "[[LW0001]]": [{"text": "2023", "script": None}],
        "[[LW0002]]": [{"text": "GDP", "script": None}],
        "[[LW0003]]": [{"text": "12%", "script": None}],
    }}
    fragment = r"年份[[LW0001]]2023，占GDP[[LW0002]]的[[LW0003]]12\%。"
    assert tex_writer.validate_fragment(item, fragment) == r"年份[[LW0001]]，占[[LW0002]]的[[LW0003]]。"
    different = "年份[[LW0001]]20231，占[[LW0002]]的[[LW0003]]。"
    assert tex_writer.validate_fragment(item, different) == different


def test_literal_math_in_saved_translation_uses_math_font():
    item = {"kind": "body", "markers": {}}
    assert tex_writer.restored(item, "节点 i′≃j′。") == r"节点 i\({}^{\prime}\)\(\simeq\)j\({}^{\prime}\)。"


def test_pdf_quality_flags_unreadable_delivery(tmp_path):
    destination = tmp_path / "unreadable.pdf"
    with pymupdf.open() as document:
        page = document.new_page(width=595, height=842)
        page.insert_text((515, 120), "overlong")
        document.save(destination)
    figure = {"id": "sample-image", "page": 1, "number": "1", "bbox": [0, 0, 500, 500]}
    report = tex_quality.verify(destination, "", [figure], {"https://example.org"}, expect_chinese=True)
    assert {issue["code"] for issue in report["issues"]} == {
        "PDF_CHINESE_NOT_SEARCHABLE", "PDF_TEXT_OVERFLOW", "PDF_FIGURE_SEPARATED", "PDF_REFERENCE_LINKS_MISSING",
    }
    assert report["pages"][0]["rendered"]
    assert report["missing_reference_links"] == ["https://example.org"]


def test_real_xelatex_draft_and_portable_bundle(tmp_path, procurement_plan):
    if not shutil.which("xelatex"):
        pytest.skip("安装 XeLaTeX 后运行实际编译验证")
    source, plan = procurement_plan
    tex_writer.preflight(tmp_path)
    outcome = tex_writer.render(tmp_path / "draft", source, plan, fake_fragments(plan))
    assert outcome["pdf"].is_file()
    assert outcome["log"].is_file()
    assert not {entry["code"] for entry in outcome["issues"]} & {
        "COMPILE_FAILED", "INVALID_FRAGMENT", "MISSING_TRANSLATION", "ASSET_MISSING", "TYPESET_GLYPH_LOSS",
    }
    with pymupdf.open(outcome["pdf"]) as rendered:
        assert "中文模拟译文" in rendered[0].get_text()
        assert {OECD, SSRN} <= {link.get("uri") for page in rendered for link in page.get_links()}
        first_page_fonts = {font[3] for font in rendered[0].get_fonts()}
    windows_fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    if os.name == "nt" and all((windows_fonts / name).is_file() for name in ("simsun.ttc", "simhei.ttf")):
        assert any("SimSun" in font for font in first_page_fonts)
        assert any("SimHei" in font for font in first_page_fonts)
        if pdftotext := shutil.which("pdftotext"):
            result = subprocess.run([pdftotext, "-f", "1", "-l", "1", "-enc", "UTF-8", str(outcome["pdf"]), "-"],
                                    capture_output=True, encoding="utf-8", check=True, timeout=30)
            assert "中文模拟译文" in result.stdout.replace(" ", "")
    unpacked = tmp_path / "rebuild"
    with ZipFile(outcome["zip"]) as archive:
        assert {"main.tex", "source-map.json", "chapters/references.tex", "pdf-review.json"} <= set(archive.namelist())
        assert len([name for name in archive.namelist() if name.startswith("assets/") and name.endswith(".png")]) == 12
        assert len([name for name in archive.namelist() if name.startswith("assets/") and name.endswith(".pdf")]) == 2
        assert all("原页" not in archive.read(name).decode() and "校订疑点" not in archive.read(name).decode()
                   for name in archive.namelist() if name.endswith(".tex"))
        review = json.loads(archive.read("pdf-review.json"))
        assert not review["issues"]
        assert all(page["rendered"] for page in review["pages"])
        assert all(figure["pdf_page"] == figure["caption_pdf_page"] for figure in review["figures"])
        assert len(review["preserved_source_formulas"]) == 2
        archive.extractall(unpacked)
    output, _ = tex_writer.compile_document(unpacked, unpacked)
    assert output.is_file()


def test_chinese_pdf_uses_placeholders_for_untranslated_prose(tmp_path, monkeypatch):
    source = tmp_path / "sample.pdf"
    with pymupdf.open() as document:
        document.new_page()
        document.save(source)

    def item(kind, key, text, **fields):
        return {
            "id": key, "kind": kind, "chapter": 1, "page": 1, "source": text,
            "issues": [], "locations": [{"page": 1}], "translate": True,
        } | fields

    plan = {
        "title": "Original title to omit",
        "authors": ["Author Name"],
        "source_sha256": "test",
        "items": [
            item("title", "title", "Original title to omit"),
            item("heading", "heading", "Untranslated section label"),
            item("body", "body", "This English paragraph was repeated."),
            item("body", "missing", "Original missing paragraph."),
            item("footnote", "invalid", "Fallback English footnote."),
            item("table", "table", "Untranslated caption", table={
                "rows": [["An English cell", "37"]],
                "cell_ids": [["cell", "number"]],
            }),
            item("table_cell", "cell", "An English cell"),
            item("table_cell", "number", "37", translate=False),
            item("table", "legacy", "Old English caption", table={"rows": [["Old English cell", "42"]]}),
        ],
        "references": [{
            "ordinal": 1, "raw_citation": "Published bibliographic title.",
            "locations": [{"page": 1}], "parts": [{"text": "Published bibliographic title."}], "issues": [],
        }],
    }
    # Use XeLaTeX when available. The source-level regression still runs on machines without it.
    if not shutil.which("xelatex"):
        monkeypatch.setattr(tex_writer, "compile_document", lambda *_: (None, "未找到 XeLaTeX"))
    result = tex_writer.render(tmp_path / "draft", source, plan, {
        "body": "这段内容已经翻译。\n\nThis English paragraph was repeated.",
        "invalid": r"\invalidmacro{错误。",
    })
    with ZipFile(result["zip"]) as archive:
        main = archive.read("main.tex").decode()
        chapter = archive.read("chapters/000.tex").decode()
        assert "Original title to omit" not in main and "Author Name" in main
        assert chapter.count("【待补译】") == 7
        unavailable = ("Untranslated", "English", "Original missing")
        assert all(text not in chapter for text in unavailable)
        assert "这段内容已经翻译。" in chapter
        assert "37" in chapter and "42" in chapter
        assert "Published bibliographic title." in archive.read("chapters/references.tex").decode()
        assert json.loads(archive.read("source-map.json"))["translation_only"]
    assert {"MISSING_TRANSLATION", "INVALID_FRAGMENT"} <= {issue["code"] for issue in result["issues"]}
    if shutil.which("xelatex"):
        assert result["pdf"]
        with pymupdf.open(result["pdf"]) as pdf:
            text = "".join(page.get_text() for page in pdf)
        assert all(word not in text for word in unavailable)
        assert "待补译" in text and "Published bibliographic title." in text


def test_compile_failure_keeps_sources_and_previous_output(tmp_path, monkeypatch):
    source = tmp_path / "sample.pdf"
    with pymupdf.open() as document:
        document.new_page()
        document.save(source)
    item = {"id": "a", "kind": "body", "chapter": 1, "page": 1, "source": "Original body",
            "issues": ["ORDER_UNCERTAIN"], "locations": [{"page": 1}], "translate": True}
    plan = {"items": [item], "authors": [], "references": [], "source_sha256": "test"}
    previous = tmp_path / "previous" / "translation.pdf"
    previous.parent.mkdir()
    previous.write_bytes(source.read_bytes())
    monkeypatch.setattr(tex_writer, "compile_document", lambda directory, output: (None, "模拟排版错误"))
    outcome = tex_writer.render(tmp_path / "draft", source, plan, {"a": "中文译文"}, {("a", "ORDER_UNCERTAIN")})
    assert outcome["pdf"] is None
    assert previous.read_bytes() == source.read_bytes()
    assert [entry["code"] for entry in outcome["issues"]] == ["COMPILE_FAILED"]
    assert outcome["log"].read_text(encoding="utf-8") == "模拟排版错误"
    with ZipFile(outcome["zip"]) as archive:
        assert "中文译文" in archive.read("chapters/000.tex").decode()
        source_map = json.loads(archive.read("source-map.json"))
        assert source_map["confirmations"] == [{"item_id": "a", "code": "ORDER_UNCERTAIN"}]
