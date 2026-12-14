import json
import csv
import hashlib
import io
import re
from pathlib import PurePosixPath
from zipfile import ZipFile

import httpx
from fastapi.testclient import TestClient

from app import exports
from app.config import Settings
from app.db import connect
from app.export_content import index_csv, note_path, translation_path
from app.main import create_app

from test_m2 import model_response, reply_note
from test_m3 import body, finish, inputs, needs_model, reply, section, start
from test_m4 import API, JEAN, JEAN_DOI, LUONG, default_vendor, get_batch, sample, wait

ORIGIN = "http://127.0.0.1:8778"
TOKEN = "m5-test-key-redact"


def settings(root, doi_enabled=True):
    return Settings(root, model_base_url="https://m5-model.test/v1", model_name="m5-fixture", model_api_key=TOKEN,
                    body_attempts=1, doi_enabled=doi_enabled, doi_interval=0, doi_attempts=1, local_base_url=ORIGIN)


def model_reply(source):
    if "component" in source:
        return reply_note(source["excerpts"], source["component"])
    return reply(source)


def submit_export(client, papers, choices=(), key=None):
    response = client.post(f"{API}/exports", json={"paper_ids": papers, "translations": list(choices)},
                           headers={"Idempotency-Key": key} if key else {})
    assert response.status_code == 202, response.text
    return response.json()


def finished_export(client, receipt):
    return wait(client, receipt["status_url"], "status", {"queued", "running"})


def download(client, receipt):
    report = finished_export(client, receipt)
    assert report["status"] == "succeeded", report
    response = client.get(report["download_url"])
    assert response.status_code == 200 and response.headers["content-type"] == "application/zip"
    with ZipFile(io.BytesIO(response.content)) as archive:
        assert archive.testzip() is None
        return {name: archive.read(name) for name in archive.namelist()}


def note(zip_contents, paper):
    return zip_contents[note_path(paper)].decode("utf-8")


def rows(zip_contents):
    raw = zip_contents["index.csv"]
    assert raw.startswith(b"\xef\xbb\xbf")
    return {row["笔记文件"]: row for row in csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""))}


from research_helpers import topic, assign_topic

def categorize(client, paper_id, category, tags):
    if category:
        assign_topic(client,paper_id,category)
    paper = client.get(f"{API}/papers/{paper_id}").json()
    response = client.patch(f"{API}/papers/{paper_id}/organization", json={
        "expected_version": paper["organization_version"], "tags": tags,
    })
    assert response.status_code == 200, response.text
    return response.json()


def included_section(paper, sec):
    return {"paper_id": paper, "scope": "section", "section_id": sec}


def assert_relative_links(files):
    for path, data in files.items():
        if not path.endswith(".md"):
            continue
        for relative in re.findall(r"\]\((\.{1,2}/[^)]+)\)", data.decode("utf-8")):
            parts = []
            for part in (PurePosixPath(path).parent / relative).parts:
                if part == "..":
                    parts.pop()
                else:
                    parts.append(part)
            assert "/".join(parts) in files, (path, relative)


def test_ac08_new_export_reads_latest_saved_category_and_tags(tmp_path):
    source, target = sample(LUONG), sample(JEAN)
    with TestClient(create_app(settings(tmp_path), httpx.MockTransport(lambda req: model_response(model_reply(inputs(req)))),
                               httpx.MockTransport(default_vendor))) as client:
        source_id = get_batch(client, source)["files"][0]["paper_id"]
        target_id = get_batch(client, target)["files"][0]["paper_id"]
        first_category = topic(client,"旧主题")["id"]
        latest_category = topic(client,'新主题，带引号"测试"')["id"]
        categorize(client, source_id, first_category, ["旧标签", "保留标签"])
        initial = submit_export(client, [source_id, target_id], key="ac08-initial")
        before = download(client, initial)
        data = categorize(client, source_id, latest_category, ["新标签", "保留标签"])
        newtag = next(tag["id"] for tag in data["tags"] if tag["name"] == "新标签")
        assert [p["id"] for p in client.get(f"{API}/papers", params={"tag_id": newtag, "research_filter": json.dumps({"topics":[latest_category]})}).json()["items"]] == [source_id]
        assert "新主题" in client.get("/papers", params={"tag_id": newtag}).text
        again = submit_export(client, [target_id, source_id], key="ac08-second")
        after = download(client, again)
        assert download(client, initial) == before
        assert submit_export(client, [source_id, target_id, source_id], key="ac08-second")["export_id"] == again["export_id"]
        assert client.post(API + "/exports", json={"paper_ids": [source_id]}, headers={"Idempotency-Key": "ac08-second"}).status_code == 409
        assert set(after) == {"index.csv", note_path(source_id), note_path(target_id)}
        assert rows(before)[note_path(source_id)]["分类"] == "旧主题"
        assert rows(after)[note_path(source_id)]["分类"] == data["category"]["name"] == '新主题，带引号"测试"'
        assert set(rows(before)[note_path(source_id)]["标签"].split("、")) == {"旧标签", "保留标签"}
        assert set(rows(after)[note_path(source_id)]["标签"].split("、")) == {"新标签", "保留标签"}
        assert "旧标签" not in note(after, source_id) and "新标签" in note(after, source_id)
        assert "作者关键词 · 原文未提供" in note(before, source_id) and "作者关键词 · 原文未提供" in note(after, source_id)
        assert f"(./paper-{target_id:06d}.md)" in note(after, source_id)
        assert f"(./paper-{source_id:06d}.md)" not in note(after, target_id)
        assert_relative_links(after)
        source_only = download(client, submit_export(client, [source_id]))
        assert f"(https://doi.org/{JEAN_DOI})" in note(source_only, source_id)
        assert "DOI 无法确认" in note(source_only, source_id) or "Crossref 未找到 DOI" in note(source_only, source_id)


def test_ac11_full_reuses_chapter_and_exports_partial_translation(tmp_path):
    calls, failed = [], set()

    def vendor(request):
        source = inputs(request)
        if "unit_id" in source:
            calls.append(source["unit_id"])
            if source["unit_id"] in failed:
                raise httpx.ReadTimeout("test timeout", request=request)
        return model_response(model_reply(source))

    with TestClient(create_app(settings(tmp_path, doi_enabled=False), httpx.MockTransport(vendor))) as client:
        paper = get_batch(client, sample(LUONG))["files"][0]["paper_id"]
        sec = section(client, paper)
        scoped = start(client, paper, sec).json()
        assert finish(client, scoped["status_url"])["status"] == "succeeded"
        chapter = body(client, paper, sec)["items"]
        used = {u["id"] for u in chapter}
        default = download(client, submit_export(client, [paper]))
        assert set(default) == {"index.csv", note_path(paper)}
        full_selection = {"paper_id": paper, "scope": "full"}
        assert client.post(API + "/exports", json={"paper_ids": [paper], "translations": [full_selection]}).status_code == 422
        expected_remaining = [u for u in body(client, paper)["items"] if u["id"] not in used and needs_model(u)]
        failed.add(expected_remaining[1]["id"])
        checkpoint = len(calls)
        full = start(client, paper).json()
        status = finish(client, full["status_url"])
        assert status["status"] == "partial" and status["progress"]["reused"] == len(chapter)
        assert calls[checkpoint:] == [u["id"] for u in expected_remaining]
        choices = client.post(API + "/export-options", json={"paper_ids": [paper]}).json()["items"][0]["scopes"]
        assert choices[0]["enabled"] and choices[0]["available"] == choices[0]["total"] - 1
        recorded = calls[:]
        files = download(client, submit_export(client, [paper], [included_section(paper, sec), full_selection]))
        assert calls == recorded
        path_full = translation_path(paper, None)
        path_chapter = translation_path(paper, sec)
        assert set(files) == {"index.csv", note_path(paper), path_chapter, path_full}
        bilingual = files[path_full].decode("utf-8")
        assert "部分译文" in bilingual.splitlines()[0] and "缺失 1 段" in bilingual
        assert "**缺少译文** · 翻译失败" in bilingual and "模型调用超时" in bilingual
        missing = expected_remaining[1]
        assert f"### P{missing['ordinal']:04d} · [PDF 文件第 {missing['page_from']} 页]" in bilingual
        full_units = body(client, paper)["items"]
        assert [int(n) for n in re.findall(r"^### P(\d+) ·", bilingual, re.M)] == [u["ordinal"] for u in full_units]
        original_chapter = files[path_chapter].decode("utf-8")
        assert "部分译文" not in original_chapter.splitlines()[0] and "缺失 0 段" in original_chapter
        assert "沿用原文公式和编号" in original_chapter
        assert "<sub>j</sub>" in original_chapter and f"{ORIGIN}/papers/{paper}/pdf-view/2" in original_chapter
        assert_relative_links(files)


def test_failed_write_retry_uses_same_snapshot_and_reuses_finished_files(tmp_path, monkeypatch):
    attempted = []
    failing = True
    writer = exports.atomic_write

    def write(path, data):
        if path.suffix != ".json":
            attempted.append(path.name)
        if failing and path.parent.name == "translations":
            raise OSError("controlled write failure")
        writer(path, data)

    monkeypatch.setattr(exports, "atomic_write", write)
    with TestClient(create_app(settings(tmp_path, doi_enabled=False), httpx.MockTransport(lambda req: model_response(model_reply(inputs(req)))))) as client:
        paper = get_batch(client, sample(LUONG))["files"][0]["paper_id"]
        sec = section(client, paper)
        finish(client, start(client, paper, sec).json()["status_url"])
        categorize(client, paper, None, ["故障前标签"])
        receipt = submit_export(client, [paper], [included_section(paper, sec)])
        broken = finished_export(client, receipt)
        missing = translation_path(paper, sec)
        assert broken["status"] == "partial" and broken["download_url"] is None
        failed_files = [f for f in broken["files"] if f["state"] == "failed"]
        assert [f["path"] for f in failed_files] == [missing]
        assert failed_files[0]["error"]["code"] == "EXPORT_WRITE_FAILED"
        assert client.get(receipt["status_url"] + "/download").status_code == 409
        assert "仅重试此文件" in client.get(receipt["page_url"]).text
        assert client.get(f"{API}/papers/{paper}/pdf").status_code == 200
        categorize(client, paper, None, ["故障后标签"])
        existing = tmp_path / "exports" / str(receipt["export_id"]) / "index.csv"
        mtime = existing.stat().st_mtime_ns
        count = len(attempted)
        failing = False
        key = {"Idempotency-Key": "retry-one-file"}
        path = f"{API}/jobs/{receipt['job_id']}/retry"
        payload = {"mode": "failed", "file": missing}
        retry = client.post(path, json=payload, headers=key)
        assert retry.status_code == 202 and retry.json()["export_id"] == receipt["export_id"]
        recovered = download(client, receipt)
        assert attempted[count:] == [PurePosixPath(missing).name] and existing.stat().st_mtime_ns == mtime
        assert "故障前标签" in note(recovered, paper) and "故障后标签" not in note(recovered, paper)
        assert client.post(path, json=payload, headers=key).json()["job_id"] == retry.json()["job_id"]
        assert client.get(f"{API}/jobs/{receipt['job_id']}?items=failed").json()["items"] == failed_files
        new = download(client, submit_export(client, [paper]))
        assert "故障后标签" in note(new, paper) and "故障前标签" not in note(new, paper)


def test_ac12_restart_offline_preserves_local_data_and_keeps_outbound_scoped(tmp_path):
    source, target = sample(LUONG), sample(JEAN)
    model_calls, doi_calls = [], []

    def vendor(request):
        assert request.url.host == "m5-model.test" and request.url.path == "/v1/chat/completions"
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        data = inputs(request)
        model_calls.append(data)
        if "unit_id" in data:
            assert set(data) - {"notation_roles"} == {"unit_id", "masked_text", "glossary"}
        elif "author_abstract" in data:
            assert set(data) == {"author_abstract"}
        elif "categories" in data:
            assert set(data) == {"title", "author_keywords", "categories", "excerpts"}
        else:
            assert set(data) == {"component", "excerpts"}
        return model_response(model_reply(data))

    def crossref(request):
        if request.url.host == "api.datacite.org":
            assert request.method == "GET" and not request.content and "authorization" not in request.headers
            assert set(request.url.params) in (set(), {"query", "prefix", "page[size]"})
            return default_vendor(request)
        assert request.method == "GET" and request.url.host == "api.crossref.org" and not request.content
        assert "authorization" not in request.headers and TOKEN not in str(request.url)
        assert set(request.url.params) == {"query.bibliographic", "rows"}
        query = request.url.params["query.bibliographic"]
        assert re.search(r" \d{4}$", query) and len(query) < 500
        doi_calls.append(query)
        return default_vendor(request)

    app = create_app(settings(tmp_path), httpx.MockTransport(vendor), httpx.MockTransport(crossref))
    with TestClient(app) as client:
        paper = get_batch(client, source)["files"][0]["paper_id"]
        cited = get_batch(client, target)["files"][0]["paper_id"]
        sec = section(client, paper)
        receipt = start(client, paper, sec).json()
        finish(client, receipt["status_url"])
        organize = categorize(client, paper, None, ["离线检查"])
        assert model_calls and doi_calls
        before_network = (len(model_calls), len(doi_calls))
        requested = submit_export(client, [paper, cited], [included_section(paper, sec)])
        files = download(client, requested)
        assert before_network == (len(model_calls), len(doi_calls))
        details = client.get(f"{API}/papers/{paper}").json()
        assert details["reading_notes"]["items"]["method"]["evidence"]
        assert any(ref["verified_doi"] == JEAN_DOI for ref in details["references"])
        previously = body(client, paper, sec)
        record = finished_export(client, requested)

    attempted = []

    def offline(request):
        attempted.append(request.url.host)
        raise httpx.ConnectError("offline", request=request)

    shut_off = httpx.MockTransport(offline)
    with TestClient(create_app(settings(tmp_path, doi_enabled=False), shut_off, shut_off)) as client:
        original = client.get(f"{API}/papers/{paper}/pdf")
        assert hashlib.sha256(original.content).digest() == hashlib.sha256(source.read_bytes()).digest()
        view = client.get(f"/papers/{paper}/pdf-view/2")
        assert view.status_code == 200 and "#page=2" in view.text
        reopened = client.get(f"{API}/papers/{paper}").json()
        for key in ("references", "abstract_translation", "reading_notes", "category", "tags"):
            assert details[key] == reopened[key]
        assert reopened["organization_version"] == organize["organization_version"]
        assert body(client, paper, sec) == previously
        assert finished_export(client, requested) == record and download(client, requested) == files
        assert download(client, submit_export(client, [paper, cited], [included_section(paper, sec)])) == files
        assert not attempted
    with connect(tmp_path) as db:
        assert not db.execute("PRAGMA foreign_key_check").fetchone()
    log = (tmp_path / "logs" / "workbench.log").read_text(encoding="utf-8")
    assert TOKEN not in log and "An attentional mechanism" not in log and all(query not in log for query in doi_calls)


def test_restart_reconciles_published_zip_and_retries_only_damaged_archive(tmp_path):
    config = settings(tmp_path, doi_enabled=False)
    with TestClient(create_app(config, httpx.MockTransport(lambda request: model_response(model_reply(inputs(request)))))) as client:
        paper = get_batch(client, sample(LUONG))["files"][0]["paper_id"]
        made = submit_export(client, [paper])
        saved = download(client, made)
        ready = finished_export(client, made)
        archive = next(file for file in ready["files"] if file["kind"] == "archive")
        path = tmp_path / "exports" / str(made["export_id"]) / archive["path"]
    # Put SQLite at the checkpoint after the final rename and before the archive result was committed.
    with connect(tmp_path) as db:
        db.execute("UPDATE jobs SET status='running',scope_json='{}' WHERE id=?", (made["job_id"],))
        db.execute("UPDATE exports SET status='running' WHERE id=?", (made["export_id"],))
        db.execute("UPDATE export_files SET state='running',sha256=NULL,byte_size=NULL WHERE export_id=? AND kind='archive'",
                   (made["export_id"],))
    original_archive = path.read_bytes()
    with TestClient(create_app(config)) as client:
        assert download(client, made) == saved and path.read_bytes() == original_archive
        assert finished_export(client, made)["job_id"] == made["job_id"]
        original_index = (path.parent / "index.csv").stat().st_mtime_ns
        path.write_bytes(original_archive[:100])
        assert client.get(made["status_url"] + "/download").status_code == 409
        broken = finished_export(client, made)
        assert broken["status"] == "partial" and not broken["download_url"]
        damaged = [f for f in broken["files"] if f["state"] == "failed"]
        assert len(damaged) == 1 and damaged[0]["kind"] == "archive" and damaged[0]["error"]["code"] == "EXPORT_FILE_CHANGED"
        retry = client.post(f"{API}/jobs/{made['job_id']}/retry", json={"mode": "failed", "file": archive["path"]})
        assert retry.status_code == 202
        assert download(client, made) == saved and (path.parent / "index.csv").stat().st_mtime_ns == original_index


def test_csv_preserves_quoted_and_multiline_values_and_writes_dangerous_text_cells():
    papers = {"1": {"id": 1, "title": '题名, "引号"\r\n下一行', "authors": ["A. Name, Jr."], "year": 2026,
                    "category": {"name": "＝1+1"}, "tags": [{"name": "  +危险开头"}]}}
    parsed = rows({"index.csv": index_csv(papers)})["notes/paper-000001.md"]
    assert parsed == {"题名": papers["1"]["title"], "作者": "A. Name, Jr.", "年份": "2026", "分类": "'＝1+1",
                      "标签": "'  +危险开头", "笔记文件": "notes/paper-000001.md"}


def test_repeated_note_claim_is_editable_in_page_and_export(tmp_path):
    def vendor(request):
        source = inputs(request)
        data = model_reply(source)
        if source.get("component") in ("method", "contribution"):
            data = {"text_zh": "提出两种新注意力机制。", "evidence": []}
        return model_response(data)

    with TestClient(create_app(settings(tmp_path, doi_enabled=False), httpx.MockTransport(vendor))) as client:
        paper = get_batch(client, sample(LUONG))["files"][0]["paper_id"]
        result = client.get(f"{API}/papers/{paper}").json()["reading_notes"]["items"]
        assert result["contribution"]["issue_code"] == "REPEATED_CLAIM"
        page = client.get(f"/papers/{paper}").text
        markdown = note(download(client, submit_export(client, [paper])), paper)
        for rendered in (page, markdown):
            assert rendered.count("提出两种新注意力机制。") == 2
            assert "待核对。候选内容与其他笔记项重复。" not in rendered
