import json
import re

import httpx
import pymupdf
from fastapi.testclient import TestClient

from app.body_text import mask
from app.config import Settings
from app.db import connect
from app.main import API, create_app
from test_m3 import import_pdf, wait_for, wire


def test_formula_hint_spacing_restores_original_formula():
    source = mask("Assume $x ≥ 1$.", [])
    marker = next(iter(source.markers))
    parts, _ = source.restore(source.text, f"假设{marker}⟪$x≥1$⟫。")
    assert "".join(part["text"] for part in parts) == "假设$x ≥ 1$。"


def paper_fixture(path):
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((60, 68), "A Trial of Local PDF Translation", fontsize=20)
        page.insert_text((60, 99), "Keira Example")
        page.insert_text((60, 141), "Abstract", fontname="hebo")
        page.insert_text((60, 162), "We evaluate a reproducible workflow.")
        page.insert_text((60, 186), "Keywords: text extraction, layout")
        page.insert_text((60, 220), "1 Introduction", fontname="hebo")
        page.insert_text((60, 246), "We describe 20 text blocks with references [1].")
        page.insert_text((60, 274), "The second paragraph describes a timeout.")
        page.insert_text((60, 314), "2 Conclusion", fontname="hebo")
        page.insert_text((60, 340), "This final paragraph verifies saved revisions.")
        page.insert_text((60, 380), "References", fontname="hebo")
        page.insert_text((60, 405), "[1] Keira Example. 2025. Local processing.")
        doc.save(path)
    return path


def start_full_translation(client, paper_id):
    response = client.post(API + "/agent-tasks", json={"paper_ids": [paper_id], "retrieval": False,
                                                     "translation": True, "include_body": True})
    assert response.status_code == 202, response.text
    return response.json()["task_ids"][0]


def get_agent(client, task_id):
    return next((item for item in client.get(API + "/agent-tasks").json()["items"] if item["id"] == task_id), None)


def test_full_translation_resumes_and_saves_text_without_legacy_export(tmp_path):
    paper = paper_fixture(tmp_path / "source.pdf")
    root = tmp_path / "library"
    seen = []
    fail_model = True
    async def model(request):
        data = json.loads(request.content)
        source = json.loads(data["messages"][-1]["content"])
        seen.append(source)
        if "masked_text" in source:
            text = source["masked_text"]
            if "describes a timeout" in text and fail_model:
                raise httpx.ReadTimeout("simulated model timeout")
            tokens = re.findall(r"\[\[LWX*\d+\]\]", text)
            result = {"text_zh": "我们用可复现的方法验证正文。 " + " ".join(tokens), "terms": []}
        elif set(source) == {"title", "author_keywords"}:
            result = {"title_zh": "本地 PDF 翻译试验" if source["title"] else None,
                      "author_keywords_zh": ["文字提取", "排版"] if source["author_keywords"] else []}
        elif "author_abstract" in source:
            result = {"text_zh": "我们评估了一项可复现的工作流程。"}
        elif "categories" in source:
            result = {"category_id": None, "tags": []}
        else:
            result = {"text_zh": None, "evidence": []}
        return httpx.Response(200, json=wire(result))

    settings = Settings(root, doi_enabled=False, body_attempts=1, model_base_url="https://model.test/v1",
                        model_name="fixture", model_api_key="test-key")

    def launch():
        return TestClient(create_app(settings, model_transport=httpx.MockTransport(model)))

    def completed(client, task_id):
        task = get_agent(client, task_id)
        return task if task and task["state"] in {"succeeded", "failed"} else None

    with launch() as client:
        paper_id = import_pdf(client, paper)
        base = f"{API}/papers/{paper_id}"
        detail = base + "/workspace-detail"
        assert client.get(detail).json()["translation"]["metadata_missing"]
        wait_for(lambda: True if all(j["status"] not in {"queued", "running", "waiting_retry"}
                                    for j in client.get(base).json()["initial_review_jobs"]) else None)
        assert sum("author_abstract" in item for item in seen) == 1
        seen.clear()
        task_id = start_full_translation(client, paper_id)
        assert wait_for(lambda: completed(client, task_id))["state"] == "failed"
        failed = client.get(detail).json()["translation"]
        assert failed["body_total"] - failed["body_available"] == 1
        assert not failed["metadata_missing"]
        assert not any("author_abstract" in item for item in seen)
        timeout_id = next(item["unit_id"] for item in seen if "describes a timeout" in item.get("masked_text", ""))

    fail_model = False
    with launch() as client:
        seen.clear()
        resumed = start_full_translation(client, paper_id)
        assert wait_for(lambda: completed(client, resumed))["state"] == "succeeded"
        assert {item["unit_id"] for item in seen} == {timeout_id}
        detail = client.get(detail).json()
        assert detail["translation"]["state"] == "ready"
        assert detail["title_zh"] == "本地 PDF 翻译试验"
        assert "我们评估了一项" in detail["abstract_translation"]["text_zh"]
        unit = client.get(base + "/body-document").json()["items"][0]["id"]
        revision_url = base + f"/body/{unit}/revisions"
        revised = "这是新保存的人工校订文本。"
        response = client.post(revision_url, json={"expected": 0, "text_zh": revised})
        assert response.status_code == 200
        assert "我们用可复现的方法" in response.json()["original"]["text_zh"]
        seen.clear()
        reused = start_full_translation(client, paper_id)
        assert wait_for(lambda: completed(client, reused))["state"] == "succeeded"
        assert not seen
        body = client.get(base + "/body-document?include_pdf=true").json()["items"]
        assert next(item for item in body if item["id"] == unit)["translation"]["text_zh"] == revised
        assert client.get(base + "/chinese-pdf/status").status_code == 404
        assert client.get(base + "/chinese-pdf?download=true").status_code == 404
        assert client.post(base + "/chinese-pdf").status_code == 404
        assert not list((root / "exports" / "chinese-pdfs").glob("*.pdf"))
        with connect(root) as db:
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []
