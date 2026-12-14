import asyncio
import json
import threading
import time
from pathlib import Path

import httpx
import pytest
from research_helpers import topic, assign_topic
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tmp" / "pdfs"
API = "/api/v1"


def settings(tmp_path, response_format="none"):
    return Settings(
        tmp_path, doi_enabled=False, model_base_url="https://test-model.example/v1",
        model_name="test-model", model_api_key="fixture-key", model_response_format=response_format,
    )


def until(predicate, timeout=35):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value is not None:
            return value
        time.sleep(.06)
    pytest.fail("工作项未在验收时限内结束")


def import_papers(client, *names):
    files = []
    for name in names:
        path = FIXTURES / name
        if not path.is_file():
            pytest.skip(f"请按 README 下载公开 PDF 样例 {name}")
        files.append(("files", (name, path.read_bytes(), "application/pdf")))
    response = client.post(API + "/import-batches", data={"notes":"yes"}, files=files)
    assert response.status_code == 202, response.text
    return response.json()["status_url"]


def complete_batch(client, url):
    def status():
        result = client.get(url).json()
        if result["state"] == "finished":
            return result
        return None

    return until(status)


def model_response(payload):
    return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {
        "content": json.dumps(payload, ensure_ascii=False),
    }}]})


def reply_note(excerpts, component):
    choices = [unit for unit in excerpts if unit["type"] == "body"] or excerpts
    assert choices
    if component == "contribution":
        return {"text_zh": "作者主张提出了创新框架。",
                "evidence": [{"unit_id": 987654321, "quote": "a quote that was never sent"}]}
    unit = choices[0]
    words = unit["text"].split()
    while len(words) > 6 and len(" ".join(words[:9])) > 130:
        words.pop(0)
    return {"text_zh": {"question": "探讨输入信息如何影响输出。", "method": "通过可在原文核对的模型进行分析。",
                        "results": "报告比较结果。"}[component],
            "evidence": [{"unit_id": unit["unit_id"], "quote": " ".join(words[:9])}]}


def test_ac10_actual_pdfs_distinct_outputs_and_local_evidence(tmp_path):
    requests = []

    def model(request):
        assert request.url.path == "/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer fixture-key"
        payload = json.loads(request.content)
        assert payload["response_format"]["type"] == "json_schema"
        assert payload["response_format"]["json_schema"]["schema"]["additionalProperties"] is False
        source = json.loads(payload["messages"][1]["content"])
        requests.append(source)
        if "author_abstract" in source:
            assert set(source) == {"author_abstract"}
            assert "An attentional mechanism" in source["author_abstract"]
            return model_response({"text_zh": "注意力机制通过选择性关注源句的部分内容改进神经机器翻译。"})
        if "categories" in source:
            assert set(source) == {"title", "author_keywords", "excerpts", "categories"}
            return model_response({"category_id": source["categories"][0]["id"], "tags": ["序列建模", "注意力"]})
        assert set(source) == {"component", "excerpts"}
        assert sum(len(unit["text"]) for unit in source["excerpts"]) < 9000
        return model_response(reply_note(source["excerpts"], source["component"]))

    tested_settings = settings(tmp_path, "json_schema")
    with TestClient(create_app(tested_settings, httpx.MockTransport(model))) as client:
        category = topic(client,"机器学习")
        other = topic(client,"通信理论")
        assert client.get("/categories").status_code == 200
        batch = complete_batch(client, import_papers(client, "D15-1166.pdf", "shannon1948.pdf"))
        assert batch["total"] == 2 and sum(batch["counts"].values()) == 2
        first_id, second_id = [row["paper_id"] for row in batch["files"]]
        first, second = [client.get(f"{API}/papers/{paper_id}").json() for paper_id in (first_id, second_id)]
        assert first["abstract"]["original_text"].startswith("An attentional mechanism")
        assert first["abstract_translation"]["text_zh"].startswith("注意力机制")
        assert second["abstract"] is None and second["abstract_translation"] is None
        assert second["abstract_source_status"] == "missing"
        assert sum("author_abstract" in request for request in requests) == 1
        notes_requests = [request for request in requests if "component" in request]
        assert len(notes_requests) == 8
        assert all(unit["type"] == "body" for request in notes_requests[4:] for unit in request["excerpts"])
        assert first["author_keywords"] == [] and first["tags"] == [] and not first["category"]
        assert not any("categories" in r for r in requests)
        assert client.patch(f"{API}/papers/{first_id}/organization",json={"expected_version":0,"tags":["序列建模","注意力"]}).status_code==200
        assign_topic(client,first_id,other["id"])
        first=client.get(f"{API}/papers/{first_id}").json()
        for paper in [first, second]:
            notes = paper["reading_notes"]["items"]
            assert set(notes) == {"question", "method", "results", "contribution"}
            units = {paper["abstract"]["id"]: paper["abstract"]} if paper["abstract"] else {}
            for offset in range(0, 5000, 200):
                body = client.get(f"{API}/papers/{paper['id']}/body", params={"limit": 200, "offset": offset}).json()
                units.update({unit["id"]: unit for unit in body["items"]})
                if offset + len(body["items"]) >= body["total"]:
                    break
            for key in ["question", "method", "results"]:
                evidence = notes[key]["evidence"][0]
                actual = units[evidence["unit_id"]]
                assert evidence["quote"] == actual["original_text"][evidence["char_from"]:evidence["char_to"]]
                assert actual["page_from"] <= evidence["page_from"] <= evidence["page_to"] <= actual["page_to"]
                page = client.get(f"/papers/{paper['id']}/pdf-view/{evidence['page_from']}")
                assert page.status_code == 200
            assert notes["contribution"]["state"] == "ready"
            assert notes["contribution"]["evidence"] == []
            html = client.get(f"/papers/{paper['id']}").text
            assert all(text in html for text in ("作者摘要原文", "中文摘要译文", "AI 阅读笔记", "研究问题",
                                                 "研究方法", "主要结果", "作者主张的贡献"))
            if paper["id"] == second_id:
                assert "尚未从 PDF 提取到摘要" in html
                assert "作者关键词" in html and "原文未提供" in html

        removed_id = next(tag["id"] for tag in first["tags"] if tag["name"] == "注意力")
        edited = client.patch(f"{API}/papers/{first_id}/organization", json={
            "tags": ["已保留"], "expected_version": first["organization_version"],
        })
        assert edited.status_code == 200, edited.text
        keep_tag = edited.json()["tags"][0]["id"]
        assert client.get(API + "/papers", params={"research_filter":json.dumps({"topics":[other["id"]]}), "tag_id": keep_tag}).json()["total"] == 1
        empty = client.get("/papers", params=[("research_filter",json.dumps({"topics":[other["id"]]})), ("tag_id", keep_tag), ("tag_id", removed_id)])
        assert empty.status_code == 200 and "清除筛选" in empty.text and "没有论文" in empty.text
        assert client.post(f"{API}/papers/{first_id}/initial-review").status_code == 202
        assert client.get(f"{API}/papers/{first_id}").json()["tags"][0]["name"] == "已保留"
        assert category["id"] != other["id"]
    with TestClient(create_app(tested_settings, httpx.MockTransport(model))) as client:
        restored = client.get(f"{API}/papers/{first_id}").json()
        assert restored["tags"][0]["name"] == "已保留"
        assert restored["category"]["id"] == other["id"] and restored["reading_notes"] == first["reading_notes"]


def test_retry_preserves_category_and_removed_tag_while_model_is_in_flight(tmp_path):
    started = threading.Event()
    release = threading.Event()
    attempts = 0

    async def model(request):
        nonlocal attempts
        payload = json.loads(request.content)
        assert "response_format" not in payload
        source = json.loads(payload["messages"][1]["content"])
        if "author_abstract" in source:
            return model_response({"text_zh": "本文介绍一种新的翻译方法。"})
        assert "categories" not in source
        attempts += 1
        started.set()
        await asyncio.to_thread(release.wait,8)
        return model_response(reply_note(source["excerpts"], source["component"]))

    with TestClient(create_app(settings(tmp_path), httpx.MockTransport(model))) as client:
        user_category=topic(client,"B 手工分类")
        url = import_papers(client, "D15-1166.pdf")
        assert started.wait(timeout=20)
        slot=client.get(url).json()["files"][0]
        assign_topic(client,slot["paper_id"],user_category["id"])
        record = client.get(f"{API}/papers/{slot['paper_id']}").json()
        assert all(j["type"]!="organize_paper" for j in record["initial_review_jobs"])
        path = f"{API}/papers/{slot['paper_id']}/organization"
        original_version = record["organization_version"]
        chosen = client.patch(path, json={
            "tags": ["已删除标签"], "expected_version": original_version,
        })
        assert chosen.status_code == 200, chosen.text
        removed_id = chosen.json()["tags"][0]["id"]
        cleared = client.patch(path, json={"tags": [], "expected_version": chosen.json()["organization_version"]})
        assert cleared.status_code == 200 and cleared.json()["tags"] == []
        assert client.patch(path, json={"tags": ["旧页面"], "expected_version": original_version}).status_code == 409
        release.set()
        complete_batch(client, url)
        persisted = client.get(f"{API}/papers/{slot['paper_id']}").json()
        assert attempts == 4
        assert persisted["category"]["id"] == user_category["id"] and persisted["category_confirmed"]
        assert persisted["tags"] == [] and persisted["tags_confirmed"]
        assert client.get(API + "/papers", params={"tag_id": removed_id}).json()["total"] == 0
        assert all(j["type"]!="organize_paper" for j in persisted["initial_review_jobs"])
