import asyncio
import json
import re
from threading import Event
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db import connect
from app.main import API, create_app
from test_m3 import import_pdf, wait_for, wire

ROOT = Path(__file__).resolve().parents[1]
PDF = ROOT / "tmp/pdfs/I17-5004.pdf"
TITLE = "Neural Machine Translation: Basics, Practical Aspects and Recent Trends"
DOI = "10.5555/workbench-i17"
REFERENCE = "10.5555/workbench-registered-reference"


def crossref(record):
    return httpx.Response(200, json={"message": record})


def crossref_work(doi, title, family, year, **fields):
    return {"DOI": doi, "title": [title], "author": [{"family": family}],
            "published": {"date-parts": [[year]]}, **fields}


def registry(request):
    if request.url.host == "api.datacite.org":
        if request.url.path.startswith("/dois/"):
            return httpx.Response(404)
        return httpx.Response(200, json={"data": [], "meta": {"total": 0}})
    route = request.url.path
    reference = {"DOI": REFERENCE, "article-title": "A separate registered reference",
                 "author": "Example", "year": "2016", "journal-title": "Test journal"}
    own = crossref_work(DOI, TITLE, "Cromieres", 2017, reference=[reference], **{"reference-count": 1})
    if route == "/works/" + DOI:
        return crossref(own)
    if route == "/works/" + REFERENCE:
        return crossref(crossref_work(REFERENCE, reference["article-title"], "Example", 2016))
    if route == "/works":
        query = request.url.params.get("query.bibliographic", "").casefold()
        return crossref({"items": [own] if "recent trends" in query else []})
    return httpx.Response(404)


def status(client, task_ids):
    tasks = client.get(API + "/agent-tasks").json()["items"]
    selected = [task for task in tasks if task["id"] in task_ids]
    return selected if len(selected) == len(task_ids) and all(task["state"] in ("failed", "succeeded") for task in selected) else None


def test_dual_agents_and_legacy_full_text_retired_on_desktop(tmp_path):
    if not PDF.is_file():
        pytest.skip("需要项目验收样例 I17-5004.pdf")
    requests = []
    registry_started = Event()
    release_registry = Event()

    async def delayed_registry(request):
        if "recent trends" in request.url.params.get("query.bibliographic", "").casefold():
            registry_started.set()
            await asyncio.to_thread(release_registry.wait, 12)
        return registry(request)

    async def mock_model(request):
        payload = json.loads(request.content)
        source = json.loads(payload["messages"][1]["content"])
        requests.append(source)
        if "records" in source:
            result = {"checked":[r["id"] for r in source["records"]],"changes":[]}
        elif "entries" in source:
            result = {"groups":[]}
        elif "instruction" in source:
            schema = payload["response_format"]["json_schema"]["schema"]
            assert schema["properties"]["title"]["anyOf"] == [{"type": "string"}, {"type": "null"}]
            assert "title" in schema["required"]
            result = {"title": "Recent Trends", "author": "Cromieres", "category": None, "tags": [], "unsupported": False}
        elif "title" in source and set(source) == {"title", "author_keywords"}:
            result = {"title_zh": "神经机器翻译及其进展", "author_keywords_zh": ["机器翻译"] if source["author_keywords"] else []}
        elif "author_abstract" in source:
            result = {"text_zh": "作者摘要译文，供正文隔离测试。"}
        elif "categories" in source:
            result = {"category_id": None, "tags": []}
        elif "masked_text" in source:
            markers = re.findall(r"\[\[LWX*\d{4,}\]\]", source["masked_text"])
            result = {"text_zh": "这是经过保护符号校验的正文译文。" + " ".join(markers), "terms": []}
        else:
            result = {"text_zh": None, "evidence": []}
        return httpx.Response(200, json=wire(result))

    settings = Settings(tmp_path, model_base_url="https://model.test/v1", model_name="fixture",
                        model_api_key="test-key", model_response_format="json_schema",
                        doi_interval=0, doi_attempts=1, body_attempts=1)
    with TestClient(create_app(settings, httpx.MockTransport(mock_model), httpx.MockTransport(delayed_registry), desktop=True)) as client:
        paper_id = import_pdf(client, PDF)
        paper_url = f"{API}/papers/{paper_id}"
        with connect(tmp_path) as db:
            db.execute("UPDATE papers SET author_keywords_json=? WHERE id=?", (json.dumps(["machine translation"]), paper_id))
        criteria = client.post(API + "/agent-filter", json={"instruction": "作者是Cromieres、标题包含Recent Trends"}).json()
        matching = client.get(API + "/papers", params={"title": criteria["title"], "author": criteria["author"]}).json()
        assert [paper["id"] for paper in matching["items"]] == [paper_id]
        assert not client.get(API + "/papers", params={"title": criteria["title"], "author": "Unrelated"}).json()["items"]
        assert client.get(paper_url + "/references").json()["audit"] is None
        original = client.get(paper_url + "/references").json()["references"]
        receipt = client.post(API + "/agent-tasks", json={"paper_ids": [paper_id]})
        assert receipt.status_code == 202
        try:
            assert registry_started.wait(8)
            translated = wait_for(lambda: status(client, [receipt.json()["task_ids"][1]]), timeout=8)
            assert translated[0]["state"] == "succeeded"
        finally:
            release_registry.set()
        items = wait_for(lambda: status(client, receipt.json()["task_ids"]))
        assert {task["role"]: task["state"] for task in items} == {"retrieval": "succeeded", "translation": "succeeded"}, items
        paper = client.get(paper_url).json()
        assert paper["title_zh"] == "神经机器翻译及其进展"
        assert paper["author_keywords_zh"] == ["机器翻译"]
        assert paper["abstract_translation"]["text_zh"].startswith("作者摘要")
        assert paper["verified_doi"] == DOI
        def audit_finished():
            audit = client.get(paper_url + "/references").json()["audit"]
            return audit if audit and audit["state"] not in ("queued", "running") else None
        assert wait_for(audit_finished)["state"] == "succeeded"
        assert [len(req["entries"]) for req in requests if "entries" in req] == [len(original)+1]
        references = client.get(paper_url + "/references").json()
        registered = next(ref for ref in references["references"] if ref["verified_doi"] == REFERENCE)
        assert registered["bibliography_source"] == "crossref"
        assert registered["locations"] == []
        assert registered["doi_url"] == "https://doi.org/" + REFERENCE
        assert urlsplit(registered["scholar_url"]).netloc == "scholar.google.com"
        assert "A separate registered reference" in parse_qs(urlsplit(registered["scholar_url"]).query)["q"][0]
        for prior, saved in zip(original, references["references"]):
            assert prior["id"] == saved["id"]
            assert prior["raw_citation"] == saved["raw_citation"]
            assert prior["locations"] == saved["locations"]
        assert not any("masked_text" in source for source in requests)
        assert sum("author_abstract" in source for source in requests) == 1

        requests.clear()
        receipt = client.post(paper_url + "/translation-jobs", json={"scope": "full"})
        assert receipt.status_code == 410
        assert client.get(paper_url + "/body-document/markdown").status_code == 410
        assert not requests
