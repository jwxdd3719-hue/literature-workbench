import asyncio
import json

import httpx
import pymupdf
from types import SimpleNamespace
from fastapi.testclient import TestClient

from app import db, pdf_reading, visual
from app import export_content
from app.main import create_app
from app.pdf.abstract import extract, recover
from test_m2 import complete_batch, model_response
from test_visual import config, engine, fixture


def test_generate(tmp_path, monkeypatch):
    fixture(tmp_path, 2)
    calls = []
    service = engine(tmp_path, calls)
    def compile_pdf(*args):
        return dict(version="test", pages=2, warnings=[])
    monkeypatch.setattr(visual, "compile_pdf", compile_pdf)

    async def run():
        await service.generate(1)
        assert pdf_reading.versions(tmp_path, 1)["visual_job"]["running"]
        await service.tasks[1]
        result = visual.load(tmp_path, 1)
        assert result["status"] == "译文 PDF 已生成", result["status"]
        assert result["draft"]["complete"] and not result["review"]
        assert [c[0] for c in calls] == [1, 2]
    asyncio.run(run())


def test_journal():
    def block(text, x, y):
        return dict(page_no=1, raw_text=text, bbox=[x, y, x+160, y+15])
    blocks = [block("A B S T R A C T", 220, 110), block("Keywords: supply", 20, 115),
              block("We investigate how a network responds to an unexpected disruption.", 220, 130),
              block("1. Introduction", 220, 155)]
    assert extract(blocks)["original_text"] == blocks[2]["raw_text"]


def test_edit(tmp_path):
    fixture(tmp_path, 1)
    with db.connect(tmp_path) as con:
        con.execute("DELETE FROM source_units WHERE kind='abstract'")
        assert recover(con, 1)
        assert recover(con, 1)
    with TestClient(create_app(config(tmp_path), desktop=True)) as client:
        url = "/api/v1/papers/1"
        assert client.get(url).json()["abstract"]["original_text"].startswith("Study")
        body = {"version":0, "fields":{"method":"新方法", "abstract_zh":"新摘要"}}
        response = client.put(url+"/notes", json=body)
        assert response.status_code == 200, response.text
        assert client.put(url+"/notes", json=body).status_code == 409
        assert client.get(url).json()["note_edits"]["fields"] == body["fields"]
        assert client.get(url+"/workspace-detail").json()["abstract_translation"]["text_zh"] == "新摘要"
        assert client.put(url+"/notes", json={"version":1, "fields":{"method":None}}).json()["fields"] == {"abstract_zh":"新摘要"}


def test_desktop_import_and_export(tmp_path):
    def vendor(request):
        source = json.loads(json.loads(request.content)["messages"][1]["content"])
        if "author_abstract" in source:
            assert "supply chains" in source["author_abstract"]
            assert "Introduction" not in source["author_abstract"]
            return model_response({"text_zh":"供应链的中文摘要。"})
        if "author_keywords" in source:
            return model_response({"title_zh":"供应链研究","author_keywords_zh":[]})
        return model_response({"text_zh":"分析供应链结构。", "evidence":[]})

    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((50,50), "Supply chain research", fontsize=18)
        page.insert_text((200,140), "A B S T R A C T")
        page.insert_text((200,165), "We investigate how supply chains respond to unexpected disruptions.")
        page.insert_text((50,230), "1. Introduction", fontsize=16)
        page.insert_text((50,260), "We consider production networks with a large number of suppliers.")
        pdf = doc.tobytes()
    with TestClient(create_app(config(tmp_path), httpx.MockTransport(vendor), desktop=True)) as client:
        response = client.post("/api/v1/import-batches", data={"notes":"yes"}, files={"files": ("paper.pdf", pdf,"application/pdf")})
        batch = complete_batch(client,response.json()["status_url"])
        pid = batch["files"][0]["paper_id"]
        url = f"/api/v1/papers/{pid}"
        paper = client.get(url).json()
        assert paper["abstract_translation"]["text_zh"] == "供应链的中文摘要。", paper["initial_review_jobs"]
        assert all(i["state"]=="ready" for i in paper["reading_notes"]["items"].values())
        assert client.put(url+"/notes", json={"version":0, "fields":{"method":"手动修改", "abstract_zh":"编辑后的摘要"}}).is_success
        with db.connect(tmp_path) as con:
            snap = export_content.snapshot(con,SimpleNamespace(paper_ids=[pid], translations=[]),"http://localhost")
        md = export_content.note(snap, snap["papers"][str(pid)])
        assert "手动修改" in md and "编辑后的摘要" in md and "待核对" not in md
        assert client.get(url).json()["reading_notes"]["items"]["method"]["text_zh"] == "分析供应链结构。"


def test_old_review_and_resume(tmp_path):
    fixture(tmp_path, 2)
    service = engine(tmp_path, [])
    state = visual.load(tmp_path, 1)
    for row in state["rows"]:
        row["state"] = "已完成"
    state.update(status="全文终审建议待确认", draft={"complete":True, "scope":[1,2]}, review={"changes":[]})
    with db.connect(tmp_path) as con:
        visual.save(con, state)
    service.recover()
    restored = visual.load(tmp_path, 1)
    assert restored["status"] == "译文 PDF 已生成"
    assert restored["review"] == state["review"]
    options = visual.Options(action="generate")
    assert visual.select_pages(restored, options)[2] == [1,2]
    restored["draft"] = None
    restored["rows"][1]["state"] = "需要处理"
    assert visual.select_pages(restored, options)[2] == [2]


def test_page_format_variations():
    from app.pdf.visual_tex import validate, typeset_fragment, safe
    import pytest
    def block(i, role, text, **fields):
        return dict(id=f"P002-B{i}", role=role, source="source", tex=text, join="new_paragraph") | fields
    blocks = [
        block(1,"body","S&OP 增加了 25%",join="continue",prev="P001-B2",rev="1"),
        block(2,"formula",r"\hat{C} \ne 0 \tag{35}"),
        block(3,"figure",r"\begin{figure}\includegraphics[width=\linewidth]{crop-fig1}\caption{图一}\end{figure}",crop=[65,55,480,520]),
        block(4,"table",r"\begin{longtable}{lll}\caption{表1 结果}\\A & B & C & D\\\end{longtable}"),
        block(5,"body",r"\item 内容",join="continue"),
    ]
    data = dict(page=2,blocks=blocks)
    validate(data,2)
    assert blocks[0]["tex"] == r"S\&OP 增加了 25\%" and blocks[0]["rev"] == 1
    assert blocks[1]["tex"] == r"\[\hat{C} \neq 0 \tag{35}\]"
    assert blocks[2]["tex"] == "图一" and blocks[2]["crop"] == [.065,.055,.48,.52]
    assert typeset_fragment(blocks[3]["tex"]).count(r"p{\dimexpr") == 4
    assert blocks[4]["join"] == "new_paragraph"
    for item in blocks:
        safe(item["tex"])
    blocks[2]["tex"] = r"\input{secret}"
    with pytest.raises(ValueError):
        validate(data,2)


def test_publisher_byline_and_soft_hyphen():
    from app.pdf.abstract import journal_byline, sidebar_keywords
    blocks = [dict(page_no=1, raw_text=text, bbox=[60, 50+i*20, 500, 65+i*20]) for i,text in enumerate([
        "A. Brown a, B. Garcia b,*, C. Wang c",
        "Keywords:\nNetworks\nDisruption risks",
        "A B S T R A C T",
        "We study manufac\u00ad\nturers in global supply networks and their responses to disruptions.",
        "1. Introduction",
    ])]
    assert journal_byline(blocks, ["A. Brown"]) == ["A. Brown","B. Garcia","C. Wang"]
    assert sidebar_keywords(blocks) == ["Networks", "Disruption risks"]
    result = extract(blocks)
    assert "manufacturers" in result["original_text"] and result["locations"][0]["page"] == 1


def test_journal_year():
    from app.pdf.abstract import journal_year
    assert journal_year([dict(page_no=1,raw_text="Received 13 October 2025"),
                         dict(page_no=1,raw_text="Int. J. Production Economics 297 (2026) 109995 ")]) == 2026
