import asyncio
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import httpx
import pymupdf
import pytest
from fastapi.testclient import TestClient

from app import body_jobs
from app.body_text import chunks, mask
from app.body_jobs import BodyWorker
from app.config import Settings
from app.db import connect, initialize
from app.main import create_app
from app.pdf.document import parse

ROOT = Path(__file__).resolve().parents[1]
PDF = ROOT / "tmp" / "pdfs" / "D15-1166.pdf"
API = "/api/v1"
ITEM_MARKER = re.compile(r"\[\[LWX*\d{4,}\]\]")
ACTIVE = {"queued", "running", "waiting_retry"}


def test_preserve_numeric_dataset_label_without_calling_model(tmp_path):
    worker = BodyWorker(Settings(tmp_path), None)
    segments, state, _, _, model = asyncio.run(worker.translate({
        "original_text": "Wiki20K 25", "protected_spans_json": "[]", "parse_state": "ready",
    }))
    assert segments == [{"text": "Wiki20K 25", "script": None}]
    assert state == "ready"
    assert model is None


def test_recover_notation_validation_with_smaller_body_requests(tmp_path):
    initialize(tmp_path)
    sentence = "The authors reported the sensitivity result for the setup on the 20NG data set, with "
    text = sentence + "4 GB RAM. CUDA was used. " + sentence + "5 GB RAM. CUDA was used again."
    masked = mask(text, [])
    literals = [masked.literal(token) for token in masked.markers]
    assert literals.count("20NG") == 2
    assert all("RAM. CUDA" not in literal for literal in literals)
    assert {"4 GB RAM", "5 GB RAM"} <= set(literals)
    assert literals.count("CUDA") == 2

    class SmallModel:
        async def complete(self, prompt, source, schema):
            markers = ITEM_MARKER.findall(source["masked_text"])
            return {"text_zh": "已验证符号 " + " ".join(markers) if len(markers) <= 5 else "漏掉符号"}

    worker = BodyWorker(Settings(tmp_path), SmallModel())
    segments, state, issues, _, _ = asyncio.run(worker.translate({
        "id": 1, "paper_id": 1, "original_text": text, "protected_spans_json": "[]", "parse_state": "ready",
    }))
    translated = "".join(segment["text"] for segment in segments)
    assert all(translated.count(token) == literals.count(token) for token in set(literals))
    assert state == "needs_review" and issues == ["MODEL_CLAUSE_RETRY"]


@pytest.fixture
def actual_pdf():
    if not PDF.is_file():
        pytest.skip("按 README 准备 Luong 等人的真实论文 D15-1166.pdf")
    return PDF


def settings_for_model(root, attempts=3):
    return Settings(
        root, model_base_url="https://model.test/v1", model_name="fixture", model_api_key="test-key",
        body_attempts=attempts, doi_enabled=False,
    )


def reply(source):
    if "masked_text" in source:
        exact = " ".join(ITEM_MARKER.findall(source["masked_text"]))
        return {"text_zh": f"本段的中文对照保留以下原文要素。{exact}", "terms": []}
    if "author_abstract" in source:
        return {"text_zh": "作者摘要的独立译文。"}
    if "categories" in source:
        return {"category_id": None, "tags": []}
    return {"text_zh": None, "evidence": []}


def wire(payload):
    return {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(payload, ensure_ascii=False)}}]}


def inputs(request):
    return json.loads(json.loads(request.content)["messages"][1]["content"])


def wait_for(callback, timeout=55):
    limit = time.monotonic() + timeout
    while time.monotonic() < limit:
        value = callback()
        if value is not None:
            return value
        time.sleep(.04)
    pytest.fail("验收等待超时")


def import_pdf(client, path):
    response = client.post(API + "/import-batches", data={"notes":"yes","doi":"yes"}, files={"files": (path.name, path.read_bytes(), "application/pdf")})
    assert response.status_code == 202, response.text
    url = response.json()["status_url"]

    def progress():
        data = client.get(url).json()
        return data if data["state"] == "finished" else None

    status = wait_for(progress)
    assert status["files"][0]["paper_id"], status
    return status["files"][0]["paper_id"]


def section(client, paper_id):
    record = client.get(f"{API}/papers/{paper_id}").json()
    return next(section["id"] for section in record["sections"] if section["title"] == "2 Neural Machine Translation")


def body(client, paper_id, section_id=None):
    scope = {"scope": "section", "section_id": section_id} if section_id is not None else {"scope": "full"}
    response = client.get(f"{API}/papers/{paper_id}/body", params=scope | {"limit": 200})
    assert response.status_code == 200, response.text
    return response.json()


def start(client, paper_id, section_id=None, key=None):
    scope = {"scope": "section", "section_id": section_id} if section_id is not None else {"scope": "full"}
    return client.post(f"{API}/papers/{paper_id}/translation-jobs", json=scope,
                       headers={"Idempotency-Key": key} if key else {})


def finish(client, url):
    def progress():
        response = client.get(url)
        assert response.status_code == 200, response.text
        data = response.json()
        return data if data["status"] not in ACTIVE else None

    return wait_for(progress)


def formulas(unit):
    return [span for span in unit["protected_spans"] if span["kind"] == "display_formula"]


def needs_model(unit):
    return bool(unit["original_text"] and not formulas(unit)
                and any(char.isalpha() for char in without_notation(unit)))


def without_notation(unit):
    masked = mask(unit["original_text"], unit["protected_spans"])
    return masked.pattern.sub("", masked.text)


def test_ac04_chapter_scope_and_full_reuse(actual_pdf, tmp_path):
    calls = []
    glossaries = {}

    def vendor(request):
        source = inputs(request)
        if "unit_id" in source:
            calls.append(source["unit_id"])
            assert set(source) - {"notation_roles"} == {"unit_id", "masked_text", "glossary"}
            glossaries[source["unit_id"]] = source["glossary"]
        return httpx.Response(200, json=wire(reply(source)))

    with TestClient(create_app(settings_for_model(tmp_path), httpx.MockTransport(vendor))) as client:
        paper_id = import_pdf(client, actual_pdf)
        section_id = section(client, paper_id)
        first = body(client, paper_id, section_id)
        expected_chapter = [unit["id"] for unit in first["items"] if needs_model(unit)]
        assert expected_chapter
        acronym_unit = next(unit for unit in first["items"] if "neural network" in unit["original_text"] and
                            "NMT" in unit["original_text"])
        with connect(tmp_path) as db:
            db.executemany(
                "INSERT INTO paper_terms(paper_id,term_key,term_en,term_zh,source_unit_id) VALUES(?,?,?,?,?)",
                [(paper_id, "nmt", "NMT", "神经机器翻译", acronym_unit["id"]),
                 (paper_id, "neural network", "neural network", "神经网络", acronym_unit["id"])],
            )
        abstract_url = f"{API}/papers/{paper_id}"
        abstract = client.get(abstract_url).json()["abstract_translation"]
        assert abstract["text_zh"] == "作者摘要的独立译文。"
        received = start(client, paper_id, section_id, key="paper-chapter")
        assert received.status_code == 202
        job = finish(client, received.json()["status_url"])
        assert job["status"] == "succeeded", job
        assert calls == expected_chapter
        assert glossaries[acronym_unit["id"]] == [{"term_en": "neural network", "term_zh": "神经网络"}]
        translated = body(client, paper_id, section_id)
        assert [unit["id"] for unit in first["items"]] == [unit["id"] for unit in translated["items"]]
        assert all(unit["translation"]["text_zh"] for unit in translated["items"])
        fragment = client.get(f"/papers/{paper_id}/body-fragment?section={section_id}")
        assert fragment.status_code == 200
        assert "中文译文" in fragment.text and '原 PDF 公式 (1)' in fragment.text
        assert start(client, paper_id, section_id, key="paper-chapter").json()["job_id"] == job["job_id"]
        assert start(client, paper_id, key="paper-chapter").status_code == 409
        cached = {unit["id"]: unit["translation"] for unit in translated["items"]}

        full = body(client, paper_id)
        expected_new = [unit["id"] for unit in full["items"] if unit["id"] not in cached and needs_model(unit)]
        receipt = start(client, paper_id, key="paper-full")
        assert receipt.status_code == 202
        whole = finish(client, receipt.json()["status_url"])
        assert whole["status"] == "succeeded"
        assert whole["progress"]["reused"] == len(cached)
        assert calls == expected_chapter + expected_new
        aligned = {unit["id"]: unit["translation"] for unit in body(client, paper_id)["items"]}
        assert all(aligned[unit_id] == initial for unit_id, initial in cached.items())
        assert client.get(abstract_url).json()["abstract_translation"] == abstract
        assert start(client, paper_id).status_code == 200


def truncate_real_formula(original, dest):
    formula = next(span for unit in parse(original)["units"] for span in formulas(unit) if span["number"] == "(1)")
    point = [glyph for span in formula["spans"] if not span["text"].strip().endswith("(1)")
             for glyph in span["glyphs"] if glyph["char"] == ")"][-1]
    with pymupdf.open(original) as pdf:
        page = pdf[formula["page"] - 1]
        x0, y0, x1, y1 = point["bbox"]
        page.add_redact_annot(((x0 + x1) / 2 - .12, (y0 + y1) / 2 - .12,
                               (x0 + x1) / 2 + .12, (y0 + y1) / 2 + .12), fill=False)
        page.apply_redactions(images=0, graphics=0)
        pdf.save(dest)


def test_ac05_original_and_truncated_formula(actual_pdf, tmp_path):
    modified = tmp_path / "controlled-truncated.pdf"
    truncate_real_formula(actual_pdf, modified)
    repaired = {}

    def vendor(request):
        source = inputs(request)
        if "masked_text" in source and source["masked_text"].startswith("In more detail"):
            unit = source["unit_id"]
            repaired[unit] = repaired.get(unit, 0) + 1
            if repaired[unit] == 1:
                return httpx.Response(200, json=wire({"text_zh": "此响应的最后一个占位符被截断：[[LW00", "terms": []}))
            assert "footnote mark" in json.loads(request.content)["messages"][0]["content"]
            corrected = reply(source) | {"terms": [{"term_en": "j", "term_zh": "j"}]}
            return httpx.Response(200, json=wire(corrected))
        return httpx.Response(200, json=wire(reply(source)))

    with TestClient(create_app(settings_for_model(tmp_path / "library"), httpx.MockTransport(vendor))) as client:
        first = import_pdf(client, actual_pdf)
        second = import_pdf(client, modified)
        for paper_id in (first, second):
            section_id = section(client, paper_id)
            receipt = start(client, paper_id, section_id)
            assert finish(client, receipt.json()["status_url"])["status"] == "succeeded"
            units = body(client, paper_id, section_id)["items"]
            formula = next(unit for unit in units if any(span["number"] == "(1)" for span in formulas(unit)))
            assert formula["page_from"] == 2
            assert formula["translation"]["text_zh"] == formula["original_text"]
            assert formula["translation"]["model_name"] is None
            png = client.get(f"{API}/papers/{paper_id}/body/{formula['id']}/formulas/0")
            assert png.status_code == 200 and png.content.startswith(b"\x89PNG")
            preview = client.get(f"/papers/{paper_id}/pdf-view/2")
            assert preview.status_code == 200 and "#page=2" in preview.text
            note = next(unit for unit in units if unit["original_text"].startswith("In more detail"))
            assert "yj" in note["translation"]["text_zh"]
            assert {"text": "j", "script": "sub"} in note["translation"]["segments"]
            assert repaired[note["id"]] == 2
            if paper_id == second:
                assert "FORMULA_TRUNCATED" in formula["issue_codes"]
                assert formula["translation"]["state"] == "needs_review" and formula["translation"]["error"] is None
                html = client.get(f"/papers/{paper_id}/body-fragment?section={section_id}").text
                assert "公式疑似截断" in html and f"/papers/{paper_id}/pdf-view/2" in html


def test_citations_values_and_protection_reject_corruption():
    source = "For x_1 < 0.05, use Eq. (12) and keep [2, 4–6]. The delay is 10 ms. Allow 45 min."
    masked = mask(source, [])
    marks = masked.pattern.findall(masked.text)
    notation = ["".join(seg["text"] for seg in masked.markers[key]) for key in marks]
    assert all(any(value in segment for segment in notation) for value in ["x_1", "<", "0.05", "(12)", "[2, 4–6]", "10 ms"])
    assert "45 min" in notation
    title = mask("3. Practical NMT ( 45 min)", [])
    number, acronym, duration = title.pattern.findall(title.text)
    answer = f"{number}⟪3⟫. 实践 {acronym}⟪NMT⟫（{duration}⟪45 分钟⟫）"
    restored, warnings = title.restore(title.text, answer)
    assert "".join(segment["text"] for segment in restored) == "3. 实践 NMT（45 min）"
    assert warnings == {"MODEL_NOTATION_FORMAT"}
    with pytest.raises(ValueError):
        title.restore(title.text, answer.replace("45 分钟", "54 分钟"))
    translated, _ = masked.restore(masked.text, "按条件比较：" + "、".join(marks))
    result = "".join(seg["text"] for seg in translated)
    assert all(value in result for value in notation)
    for incorrect in [marks[:-1], marks + marks[:1]]:
        with pytest.raises(ValueError):
            masked.restore(masked.text, "中文译文" + " ".join(incorrect))
    reordered, _ = masked.restore(masked.text, "中文允许调整句内词序。" + " ".join(reversed(marks)))
    assert all(value in "".join(segment["text"] for segment in reordered) for value in notation)
    assert "⟪[2, 4–6]⟫" in masked.for_model(masked.text)
    assert masked.unmask(masked.text) == source
    citation = mask("Follow NMT (Author, 2016a) –> SGD and cite [2].", [])
    recovered, review = citation.restore_literals(citation.text, "使用NMT（作者，2016a） –> SGD，并引用[2]。")
    assert "MODEL_NOTATION_FORMAT" in review and "2016a" in "".join(piece["text"] for piece in recovered)
    with pytest.raises(ValueError):
        citation.restore_literals(citation.text, "使用NMT（作者，2016b） –> SGD，并引用[2]。")
    echoed, _ = masked.restore(masked.text, "中文。" + " ".join(mark + masked.hint(mark) for mark in marks))
    assert all(value in "".join(segment["text"] for segment in echoed) for value in notation)
    misplaced_punctuation = marks[0].replace("LW00", "LW00、")
    repaired, issues = masked.restore(
        masked.text, "中文。" + misplaced_punctuation + masked.hint(marks[0]) + " ".join(marks[1:])
    )
    assert "MODEL_NOTATION_FORMAT" in issues and repaired[1]["text"] == notation[0]
    contextual = mask("The conditional probability p(y|x) applies to the source sentence x_1.", [])
    probability, sentence = contextual.pattern.findall(contextual.text)
    _, issues = contextual.restore(contextual.text, f"源句 {probability} 的条件概率 {sentence}。")
    assert "MODEL_NOTATION_CONTEXT" in issues
    word = mask("We parameterize the probability of decoding each word y_j.", [])
    marker = word.pattern.findall(word.text)[0]
    _, issues = word.restore(word.text, f"对解码每个词的概率 {marker} 参数化。")
    assert "MODEL_NOTATION_CONTEXT" in issues
    _, issues = word.restore(word.text, f"对解码每个词 {marker} 的概率参数化。")
    assert not issues
    longer = mask(("For |x| use Eq. (1) and cite [2]. " * 56), [])
    pieces = list(chunks(longer, limit=125))
    assert len(pieces) > 1 and all(len(piece) <= 125 for piece in pieces)
    assert [m for piece in pieces for m in longer.pattern.findall(piece)] == longer.pattern.findall(longer.text)


def test_ac09_timeout_failure_only_retry_and_separate_parse_warning(actual_pdf, tmp_path):
    calls = []
    broken = set()

    def vendor(request):
        source = inputs(request)
        if "unit_id" in source:
            calls.append(source["unit_id"])
            if source["unit_id"] in broken:
                raise httpx.ReadTimeout("controlled timeout", request=request)
        return httpx.Response(200, json=wire(reply(source)))

    with TestClient(create_app(settings_for_model(tmp_path, attempts=1), httpx.MockTransport(vendor))) as client:
        paper_id = import_pdf(client, actual_pdf)
        section_id = section(client, paper_id)
        watched = [unit["id"] for unit in body(client, paper_id, section_id)["items"] if needs_model(unit)]
        first, target = watched[:2]
        broken.add(target)
        # Exercise a model failure on a paragraph carrying an independent, persisted parser warning.
        with connect(tmp_path) as db:
            db.execute("UPDATE source_units SET parse_state='needs_review',issue_codes_json=? WHERE id=?",
                       (json.dumps(["GLYPH_LOSS"]), target))
        receipt = start(client, paper_id, section_id)
        failed = finish(client, receipt.json()["status_url"])
        assert failed["status"] == "partial"
        only = client.get(receipt.json()["status_url"], params={"items": "failed"}).json()["items"]
        assert len(only) == 1 and only[0]["unit_id"] == target and only[0]["error"]["code"] == "MODEL_TIMEOUT"
        previous = {unit["id"]: unit for unit in body(client, paper_id, section_id)["items"]}
        assert previous[first]["translation"]["state"] == "ready"
        assert previous[target]["parse_state"] == "needs_review"
        assert previous[target]["translation"]["state"] == "failed"
        page = client.get(f"/papers/{paper_id}/body-fragment?section={section_id}").text
        failed_panel = page.split(f'id="unit-{target}"', 1)[1].split("</article>", 1)[0]
        assert "原文解析待核对" in failed_panel and "模型调用超时" in failed_panel
        broken.clear()
        number_of_calls = len(calls)
        resubmitted = client.post(receipt.json()["status_url"] + "/retry", json={"mode": "failed"},
                                  headers={"Idempotency-Key": "retry-only-timeout"})
        assert resubmitted.status_code == 202
        complete = finish(client, resubmitted.json()["status_url"])
        assert complete["retry_of_job_id"] == failed["job_id"] and complete["progress"]["total"] == 1
        assert calls[number_of_calls:] == [target]
        later = {unit["id"]: unit for unit in body(client, paper_id, section_id)["items"]}
        assert later[first] == previous[first]
        assert later[target]["translation"]["state"] == "needs_review"
        assert later[target]["translation"]["error"] is None
        assert later[target]["locations"] == previous[target]["locations"]


def local_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.mark.parametrize("stays_limited", [False, True])
def test_ac09_rate_limit_honors_retry_after_and_tracks_exhaustion(actual_pdf, tmp_path, monkeypatch, stays_limited):
    clock = [1000.0]
    monkeypatch.setattr(body_jobs, "time", SimpleNamespace(time=lambda: clock[0]))
    target, attempts = [], []

    def vendor(request):
        source = inputs(request)
        if target and source.get("unit_id") == target[0]:
            attempts.append(clock[0])
            if len(attempts) == 1 or stays_limited:
                return httpx.Response(429, headers={"Retry-After": "5"})
        return httpx.Response(200, json=wire(reply(source)))

    with TestClient(create_app(settings_for_model(tmp_path, attempts=2), httpx.MockTransport(vendor))) as client:
        paper_id = import_pdf(client, actual_pdf)
        section_id = section(client, paper_id)
        target.append(next(u["id"] for u in body(client, paper_id, section_id)["items"] if needs_model(u)))
        receipt = start(client, paper_id, section_id).json()

        def waiting():
            status = client.get(receipt["status_url"]).json()
            return status if status["status"] == "waiting_retry" else None

        status = wait_for(waiting)
        assert status["progress"]["retry_wait"] == 1 and status["progress"]["completed"] > 0
        clock[0] += 4
        time.sleep(.35)
        assert attempts == [1000.0] and waiting()
        clock[0] += 1
        outcome = finish(client, receipt["status_url"])
        assert attempts == [1000.0, 1005.0]
        if stays_limited:
            assert outcome["status"] == "partial"
            failed = client.get(receipt["status_url"], params={"items": "failed"}).json()["items"]
            assert len(failed) == 1 and failed[0]["error"]["code"] == "MODEL_RATE_LIMITED"
        else:
            assert outcome["status"] == "succeeded"


@contextmanager
def workbench(root, model_port):
    port = local_port()
    env = os.environ | {
        "DATA_DIR": str(root), "MODEL_BASE_URL": f"http://127.0.0.1:{model_port}/v1",
        "MODEL_API_KEY": "m3-restart-test-key", "MODEL_NAME": "restart-fixture", "MODEL_RESPONSE_FORMAT": "none",
        "MODEL_BODY_ATTEMPTS": "1",
        "CROSSREF_ENABLED": "false",
    }
    with subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port),
         "--no-access-log"], cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    ) as process, httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=8) as client:
        try:
            def health():
                assert process.poll() is None, f"工作台启动失败，退出码 {process.returncode}"
                try:
                    response = client.get(API + "/health")
                except httpx.TransportError:
                    return None
                return response if response.status_code == 200 else None

            wait_for(health, 45)
            yield process, client
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=8)


def test_process_kill_and_restart_resume_only_unfinished(actual_pdf, tmp_path):
    target = []
    release = threading.Event()
    blocked = threading.Event()
    calls = []

    class ModelServer(BaseHTTPRequestHandler):
        def do_POST(self):
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            source = json.loads(req["messages"][1]["content"])
            unit_id = source.get("unit_id")
            if unit_id is not None:
                calls.append(unit_id)
            if target and unit_id == target[0] and not release.is_set():
                blocked.set()
                release.wait(timeout=20)
            response = json.dumps(wire(reply(source))).encode()
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)
            except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
                pass

        def log_message(self, format, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), ModelServer) as model:
        service = threading.Thread(target=model.serve_forever, daemon=True)
        service.start()
        try:
            with workbench(tmp_path, model.server_port) as (process, client):
                paper_id = import_pdf(client, actual_pdf)
                section_id = section(client, paper_id)
                watched = [unit["id"] for unit in body(client, paper_id, section_id)["items"] if needs_model(unit)]
                target.append(watched[1])
                receipt = start(client, paper_id, section_id).json()
                assert blocked.wait(timeout=10)
                assert start(client, paper_id, section_id, key="parallel-same").json()["job_id"] == receipt["job_id"]
                conflict = start(client, paper_id, key="parallel-full")
                assert conflict.status_code == 409
                assert conflict.json()["error"]["job_id"] == receipt["job_id"]
                before = {unit["id"]: unit for unit in body(client, paper_id, section_id)["items"]}
                assert before[watched[0]]["translation"]["text_zh"]
                assert before[watched[1]]["translation"]["work_state"] == "running"
                assert calls == watched[:2]
                process.kill()
                process.wait(timeout=8)
                release.set()
            with workbench(tmp_path, model.server_port) as (_, client):
                original_job = client.get(receipt["status_url"]).json()
                assert original_job["status"] == "interrupted" and original_job["progress"]["interrupted"] == 1
                body_after = {unit["id"]: unit for unit in body(client, paper_id, section_id)["items"]}
                assert body_after[watched[0]] == before[watched[0]]
                assert body_after[watched[1]]["translation"]["error"]["code"] == "TRANSLATION_INTERRUPTED"
                assert len(calls) == 2
                response = client.post(receipt["status_url"] + "/retry", json={"mode": "unfinished"})
                assert response.status_code == 202, response.text
                assert finish(client, response.json()["status_url"])["status"] == "succeeded"
                assert calls[2:] == watched[1:]
                complete = {unit["id"]: unit for unit in body(client, paper_id, section_id)["items"]}
                assert complete[watched[0]] == before[watched[0]]
                assert complete[watched[1]]["locations"] == before[watched[1]]["locations"]
                with connect(tmp_path) as db:
                    count = db.execute("SELECT count(*) FROM translations WHERE unit_id=?", (watched[0],)).fetchone()[0]
                    assert count == 1
        finally:
            release.set()
            model.shutdown()
            service.join(timeout=5)
