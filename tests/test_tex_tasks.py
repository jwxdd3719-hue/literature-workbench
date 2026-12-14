import hashlib
import io
import json
import re
import shutil
import time
from dataclasses import replace
from threading import Event
from zipfile import ZipFile

import httpx
import pymupdf
from fastapi.testclient import TestClient

from app import chinese_pdfs, db as storage, tex_planning
from app.config import ROOT, Settings
from app.db import connect
from app.imports import persist
from app.main import create_app
from app.model_connections import ModelBinding
from app.pdf import tex_writer
from app.pdf.document import parse
from app.tex_planning import request_groups, split_paragraph
from test_m1 import API, await_batch, submit


FIRST = ModelBinding(connection_id="translate", version=1, model="fictional-translation")
REVIEW = ModelBinding(connection_id="review", version=2, model="fictional-review")


class MockCatalog:
    def __init__(self):
        self.removed = set()

    def bindings(self, translation, review):
        return translation or FIRST, review or translation or FIRST

    def resolve(self, binding, settings):
        from app.model_client import ModelError

        if binding in self.removed:
            raise ModelError("MODEL_REBIND_REQUIRED")
        return replace(settings, model_base_url=f"https://{binding.connection_id}.example/v1",
                       model_name=binding.model, model_api_key="mock-key")


def paper_content():
    with pymupdf.open() as document:
        page = document.new_page()
        for y, text, size, font in (
            (75, "Chapter-based translation controls for networks", 18, "hebo"),
            (125, "Abstract", 12, "hebo"),
            (145, "A discussion of procurement and temporal dependencies.", 11, "helv"),
            (200, "1 Introduction", 13, "hebo"),
            (230, "This short paragraph introduces the network and its objective.", 11, "helv"),
            (272, "The counterpart chooses a compatible link and agrees on a price.", 11, "helv"),
            (325, "2 Analysis", 13, "hebo"),
            (355, "This section evaluates the result in a controlled environment.", 11, "helv"),
            (414, "3 Conclusions", 13, "hebo"),
            (443, "The evidence supports the final statement in this example.", 11, "helv"),
        ):
            page.insert_text((65, y), text, fontsize=size, fontname=font)
        return document.tobytes()


def tex_path(client):
    batch = await_batch(client, submit(client, [("sample-copy.pdf", paper_content())]))
    return f"{API}/papers/{batch['files'][0]['paper_id']}/tex"


def apply(client, path, action, **values):
    response = client.patch(path, json={"action": action} | values)
    assert response.status_code == 200, response.text
    return response.json()


def wait(client, path, allowed=None):
    until = time.monotonic() + 45
    while time.monotonic() < until:
        state = client.get(path).json()
        if state["state"] not in {"queued", "running", "pausing"}:
            assert allowed is None or state["state"] in allowed, state["error"]
            return state
        time.sleep(.08)
    raise AssertionError(f"Still running: {state['stage']}")


def translated(segment):
    markers = re.findall(r"\[\[LW[0-9]+\]\]", segment["source"])
    return {"id": segment["id"], "tex": "这是用于验证搜索和保存的中文段落。" + " ".join(markers)}


def model_reply(segments, finish="stop", usage=True, truncate=False):
    content = json.dumps({"segments": segments}, ensure_ascii=False)
    if truncate:
        content = content[:-2] + ', {"id": "cut-off'
    response = {"choices": [{"message": {"content": content}, "finish_reason": finish}]}
    if usage:
        response["usage"] = {"prompt_tokens": 41, "completion_tokens": 17, "total_tokens": 58}
    return httpx.Response(200, json=response)


def test_tex_preflight_truncation_scoped_rebind_review_and_compile(tmp_path, monkeypatch):
    settings = Settings(tmp_path / "isolated", doi_enabled=False)
    catalog, model_calls, checks = MockCatalog(), [], []
    fail_preflight = [True]
    actual_preflight = tex_writer.preflight

    def preflight():
        checks.append("preflight")
        if fail_preflight[0]:
            raise tex_writer.TexCompileError("test font missing")

    def response(request):
        assert checks and not fail_preflight[0]
        payload = json.loads(request.content)
        segments = json.loads(payload["messages"][1]["content"])["segments"]
        model_calls.append((request.url.host, [segment["id"] for segment in segments]))
        if "tex" in segments[0]:
            assert request.url.host == "review.example"
            return model_reply([{"id": segment["id"], "issues": [{"code": "conclusion", "message": "请核对结论。"}]}
                                for segment in segments], usage=False)
        result = [translated(segment) for segment in segments]
        if len(result) > 1 and request.url.host == "translate.example" and len(model_calls) == 1:
            return model_reply(result[:1], "length", truncate=True)
        return model_reply(result)

    monkeypatch.setattr(tex_writer, "preflight", preflight)
    with TestClient(create_app(settings, model_transport=httpx.MockTransport(response), desktop=True,
                               model_connections=catalog)) as client:
        path = tex_path(client)
        preview = client.post(path).json()
        assert not model_calls and preview["state"] == "preview"
        apply(client, path, "start", translation=FIRST.model_dump(), review=REVIEW.model_dump(),
              input_rate=1, output_rate=2, cost_limit=.000001)
        failed = wait(client, path, {"paused"})
        assert failed["error"]["code"] == "TEX_PREFLIGHT_FAILED"
        assert "test font missing" in client.get(path + "/log").text
        fail_preflight[0] = False
        # Keep both rates when changing only the cap.
        apply(client, path, "resume")
        assert wait(client, path, {"paused"})["error"]["code"] == "TEX_COST_LIMIT"
        assert not model_calls
        apply(client, path, "budget", cost_limit=None)
        apply(client, path, "resume")
        state = wait(client, path, {"attention"})
        assert state["translation"] == FIRST.model_dump() and state["review"] == REVIEW.model_dump()
        missed = [item["id"] for item in state["items"] if item["translate"] and not item["tex"]]
        assert missed and state["usage"]["translation"]["api"]["requests"] == 1
        assert any(row["finish_reason"] == "length" for row in state["requests"])
        assert not state["artifacts"]["pdf"] and not state["artifacts"]["draft"]
        apply(client,path,"compile")
        state = wait(client,path)
        assert state["artifacts"]["draft"] and len(model_calls)==1
        missing = next(issue for issue in state["issues"] if issue["code"] == "MISSING_TRANSLATION")
        assert not missing["confirmable"]

        catalog.removed.add(FIRST)
        assert client.get(path).json()["state"] == "needs_rebind"
        swap = ModelBinding(connection_id="local-repair", version=3, model="fictional-repair")
        calls_before = len(model_calls)
        apply(client, path, "retry", ids=missed, binding=swap.model_dump())
        state = wait(client, path, {"attention", "compiled", "needs_rebind"})
        assert all(host=="local-repair.example" for host,_ in model_calls[calls_before:])
        assert [k for _,group in model_calls[calls_before:] for k in group] == missed
        assert state["translation"] == FIRST.model_dump()
        assert state["usage"]["retry"]["api"]["requests"] == len(model_calls)-calls_before
        apply(client, path, "rebind", phase="translation", binding=swap.model_dump())
        picked = next(item for item in state["items"] if item["id"] == missed[0])
        apply(client, path, "review", ids=[picked["id"]], deep=True)
        state = wait(client, path, {"attention"})
        assert model_calls[-1] == ("review.example", [picked["id"]])
        assert state["usage"]["review"]["estimate"]["requests"] >= 1
        issue = next(issue for issue in state["issues"] if issue["code"] == "conclusion")
        assert issue["page"] == picked["page"] and issue["confirmable"]
        apply(client, path, "publish")
        assert wait(client, path, {"attention"})["error"]["code"] == "TEX_ISSUES_PENDING"
        for issue in client.get(path).json()["issues"]:
            if issue["confirmable"] and not issue["confirmed"]:
                apply(client, path, "confirm", issue_id=issue["id"])
        apply(client, path, "publish")
        assert wait(client, path, {"published"})["artifacts"]["source"]
        published = client.get(path + "/pdf").content
        with pymupdf.open(stream=published, filetype="pdf") as pdf:
            assert any("用于验证搜索" in page.get_text() for page in pdf)
        with ZipFile(io.BytesIO(client.get(path + "/source").content)) as archive:
            assert {"main.tex", "source-map.json", "pdf-review.json"} <= set(archive.namelist())
        verify = tex_writer.tex_quality.verify

        def fail_pdf_quality(*args, **kwargs):
            report = verify(*args, **kwargs)
            report["issues"].append({"item_id": None, "page": None, "code": "PDF_TEXT_OVERFLOW",
                                     "message": "译稿第 1 页有文字越过正文边界。"})
            return report

        with monkeypatch.context() as checking:
            checking.setattr(tex_writer.tex_quality, "verify", fail_pdf_quality)
            apply(client, path, "publish")
            state = wait(client, path, {"attention"})
            overflow = next(issue for issue in state["issues"] if issue["code"] == "PDF_TEXT_OVERFLOW")
            assert not overflow["confirmable"]
            assert client.patch(path, json={"action": "confirm", "issue_id": overflow["id"]}).status_code == 409
            assert client.get(path + "/pdf").content == published
        count = len(model_calls)
        apply(client, path, "edit", ids=[picked["id"]], tex=picked["tex"] + "人工校订。", revision=picked["revision"])
        history = client.get(path + "/history/" + picked["id"]).json()
        assert [entry["origin"] for entry in history] == ["manual", "model"]
        compile_document = tex_writer.compile_document
        monkeypatch.setattr(tex_writer, "compile_document", lambda *args: (None, "simulated XeLaTeX error"))
        apply(client, path, "compile")
        state = wait(client, path, {"attention"})
        assert state["error"]["code"] == "TEX_COMPILE_FAILED"
        assert state["artifacts"]["draft"] and client.get(path + "/pdf").content == published
        assert "simulated XeLaTeX error" in client.get(path + "/log").text
        monkeypatch.setattr(tex_writer, "compile_document", compile_document)
        monkeypatch.setattr(tex_writer, "preflight", actual_preflight)
        apply(client, path, "compile")
        assert wait(client, path)["artifacts"]["draft"]
        assert len(model_calls) == count


def test_tex_pause_then_restart_uses_saved_paragraphs(tmp_path, monkeypatch):
    settings = Settings(tmp_path / "isolated", doi_enabled=False)
    entered, release = Event(), Event()
    requests = []
    monkeypatch.setattr(tex_writer, "preflight", lambda: None)

    async def response(request):
        import asyncio

        segments = json.loads(json.loads(request.content)["messages"][1]["content"])["segments"]
        requests.append([segment["id"] for segment in segments])
        if len(requests) == 1:
            entered.set()
            assert await asyncio.to_thread(release.wait, 20)
            return httpx.Response(503)
        return model_reply([translated(segment) for segment in segments], usage=False)

    def application():
        return create_app(settings, model_transport=httpx.MockTransport(response), desktop=True,
                          model_connections=MockCatalog())

    with TestClient(application()) as client:
        path = tex_path(client)
        assert client.post(path).status_code == 200
        apply(client, path, "start", translation=FIRST.model_dump())
        assert entered.wait(15)
        assert apply(client, path, "pause")["state"] in {"pausing", "paused"}
        release.set()
        paused = wait(client, path, {"paused"})
        assert len(requests) == 1 and paused["usage"]["translation"]["unknown"]["requests"] == 1
        paragraph = next(item for item in paused["items"] if item["id"] == requests[0][0])
        apply(client, path, "edit", ids=[paragraph["id"]], tex=translated(
            {"id": paragraph["id"], "source": paragraph.get("prompt_source", paragraph["source"])}
        )["tex"], revision=0)
    with TestClient(application()) as client:
        assert len(requests) == 1
        apply(client, path, "resume")
        final = wait(client, path)
        assert all(paragraph["id"] not in request for request in requests[1:])
        assert next(item for item in final["items"] if item["id"] == paragraph["id"])["status"] == "edited"
        with connect(settings.data_dir) as db:
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_short_and_oversize_chapters_split_on_natural_boundaries():
    def items(chapter, count):
        return [{"id": f"{chapter}-{index}", "chapter": chapter, "subsection": index // 3,
                 "source": "paragraph " * 55} for index in range(count)]

    document = items(1, 2) + items(2, 12)
    groups = list(request_groups(document, target=800))
    assert groups[0] == ["1-0", "1-1"]
    assert groups[1:] == [[f"2-{index}" for index in range(start, start + 3)] for start in range(0, 12, 3)]
    assert [ident for group in groups for ident in group] == [item["id"] for item in document]

    single = document[0] | {"prompt_source": "source material " * 80 + "[[LW0001]] ⟪4.8 kg⟫ " + "word " * 150,
                            "markers": {"[[LW0001]]": [{"text": "4.8 kg"}]}}
    parts = split_paragraph(single, target=120)
    assert len(parts) > 2 and {part["id"] for part in parts} == {single["id"]}
    assert sum("[[LW0001]] ⟪4.8 kg⟫" in part["prompt_source"] for part in parts) == 1
    assert sum(bool(part["markers"]) for part in parts) == 1


def test_each_chapter_request_has_at_most_thirty_segments():
    document = [
        {"id": f"{chapter}-{index}", "chapter": chapter, "subsection": index // 15,
         "source": "A short paragraph."}
        for chapter, count in ((1, 30), (2, 31), (3, 66))
        for index in range(count)
    ]
    groups = list(request_groups(document))
    assert len(groups[0]) == 30
    assert groups[1:3] == [[f"2-{index}" for index in range(15)], [f"2-{index}" for index in range(15, 31)]]
    assert all(1 <= len(group) <= 30 for group in groups)
    assert all(len({item_id.split("-")[0] for item_id in group}) == 1 for group in groups)
    assert [item_id for group in groups for item_id in group] == [item["id"] for item in document]


def test_resume_old_oversize_request_preserves_saved_segments_and_usage_phase(tmp_path, monkeypatch):
    settings = Settings(tmp_path / "isolated", doi_enabled=False)
    monkeypatch.setattr(tex_writer, "preflight", lambda: None)
    calls = []

    def response(request):
        segments = json.loads(json.loads(request.content)["messages"][1]["content"])["segments"]
        calls.append([item["id"] for item in segments])
        return model_reply([translated(item) for item in segments])

    with TestClient(create_app(settings, model_transport=httpx.MockTransport(response), desktop=True,
                               model_connections=MockCatalog())) as client:
        path = tex_path(client)
        task_id = client.post(path).json()["id"]
        with connect(settings.data_dir) as db:
            plan = json.loads(db.execute("SELECT plan_json FROM tex_tasks WHERE id=?", (task_id,)).fetchone()[0])
            seed = next(item for item in plan["items"] if item["kind"] == "body")
            ids = [f"paragraph-{index:02}" for index in range(40)]
            plan["items"] = [seed | {"id": item_id, "subsection": index // 20} for index, item_id in enumerate(ids)]
            db.execute("DELETE FROM tex_items WHERE task_id=?", (task_id,))
            db.executemany("INSERT INTO tex_items(task_id,item_id,ordinal,status) VALUES(?,?,?,'missing')",
                           [(task_id, item_id, index) for index, item_id in enumerate(ids)])
            edition = translated({"id": ids[0], "source": seed.get("prompt_source", seed["source"])})["tex"]
            db.execute("UPDATE tex_items SET status='translated',revision=1 WHERE task_id=? AND item_id=?",
                       (task_id, ids[0]))
            db.execute("INSERT INTO tex_revisions(task_id,item_id,revision,tex,origin) VALUES(?,?,1,?,'model')",
                       (task_id, ids[0], edition))
            db.execute("""UPDATE tex_tasks SET state='paused',started=1,plan_json=?,translation_binding=?,review_binding=?
                          WHERE id=?""", (json.dumps(plan), FIRST.model_dump_json(), FIRST.model_dump_json(), task_id))
            operation = db.execute("INSERT INTO tex_operations(task_id,kind,remaining_json) VALUES(?,'translation',?)",
                                   (task_id, json.dumps(ids[1:]))).lastrowid
            db.execute("""INSERT INTO tex_usage(task_id,operation_id,phase,binding_json,scope_json,reserved_input,reserved_output)
                          VALUES(?,?,'translation',?,?,1,1)""",
                       (task_id, operation, FIRST.model_dump_json(), json.dumps(ids[:1])))
        assert not calls
        apply(client, path, "resume")
        status = wait(client, path, {"compiled"})
        assert [item_id for group in calls for item_id in group] == ids[1:]
        assert len(calls) > 1 and all(len(group) <= 30 for group in calls)
        assert all(row["phase"] == "translation" for row in status["requests"])
        assert all(item["tex"] for item in status["items"])
        with connect(settings.data_dir) as db:
            assert db.execute("SELECT remaining_json FROM tex_operations WHERE id=?", (operation,)).fetchone()[0] == "[]"


def test_migration_uses_unique_manual_revision_and_keeps_old_pdf(tmp_path, monkeypatch):
    root = tmp_path / "v11-library-copy"
    migrations = tmp_path / "v11-source" / "migrations"
    migrations.mkdir(parents=True)
    for path in (ROOT / "migrations").glob("*.sql"):
        if int(path.name.split("_", 1)[0]) <= 11:
            shutil.copyfile(path, migrations / path.name)
    with monkeypatch.context() as context:
        context.setattr(storage, "ROOT", migrations.parent)
        storage.initialize(root)

    content = paper_content()
    pdf = root / "pdfs" / "1.pdf"
    pdf.write_bytes(content)
    with connect(root) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 11
        paper_id = persist(db, {"id": -1, "original_name": "sample-copy.pdf",
                                "sha256": hashlib.sha256(content).hexdigest(), "byte_size": len(content)}, parse(pdf))
        db.execute("UPDATE papers SET storage_state='ready' WHERE id=?", (paper_id,))
        row = db.execute("SELECT id,original_text FROM source_units WHERE paper_id=? AND kind='body' ORDER BY ordinal",
                         (paper_id,)).fetchone()
        db.execute("INSERT INTO translations(unit_id,text_zh,state) VALUES(?,'历史模型译文','ready')", (row["id"],))
        old_revision = db.execute("INSERT INTO translation_revisions(unit_id,text_zh,source) VALUES(?,?,'manual')",
                                  (row["id"], "只复用可唯一对应的人工校订。")).lastrowid
        db.execute("INSERT INTO chinese_pdfs(paper_id,layout_json,artifact_key) VALUES(?,'{}','legacy')", (paper_id,))
    previous = chinese_pdfs.artifact(root, paper_id, "legacy")
    previous.parent.mkdir(parents=True, exist_ok=True)
    previous.write_bytes(content)

    with TestClient(create_app(Settings(root, doi_enabled=False), desktop=True)) as client:
        path = f"{API}/papers/{paper_id}/tex"
        result = client.post(path)
        assert result.status_code == 200, result.text
        reused = next(item for item in result.json()["items"] if item["source"] == row["original_text"])
        assert reused["status"] == "reused" and reused["tex"] == "只复用可唯一对应的人工校订。"
        history = client.get(path + "/history/" + reused["id"]).json()
        assert history[0]["old_revision_id"] == old_revision
        assert client.get(f"{API}/papers/{paper_id}/chinese-pdf").status_code == 404
        assert previous.read_bytes() == content
    with connect(root) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 31
        assert db.execute("SELECT text_zh FROM translations WHERE unit_id=?", (row["id"],)).fetchone()[0] == "历史模型译文"
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_oversized_paragraph_keeps_completed_parts_on_scoped_retry(tmp_path, monkeypatch):
    settings = Settings(tmp_path / "isolated", doi_enabled=False)
    monkeypatch.setattr(tex_writer, "preflight", lambda: None)
    monkeypatch.setattr(tex_planning, "INPUT_TARGET", 100)
    calls = []

    def response(request):
        supplied = json.loads(json.loads(request.content)["messages"][1]["content"])
        part = supplied["paragraph_part"]
        calls.append((part["index"], [entry["id"] for entry in supplied["segments"]]))
        if part["index"] == 2 and len(calls) == 2:
            return httpx.Response(503)
        return model_reply([translated(segment) for segment in supplied["segments"]])

    with TestClient(create_app(settings, model_transport=httpx.MockTransport(response), desktop=True,
                               model_connections=MockCatalog())) as client:
        path = tex_path(client)
        preview = client.post(path).json()
        item = next(item for item in preview["items"] if item["kind"] == "body")
        with connect(settings.data_dir) as db:
            raw = db.execute("SELECT plan_json FROM tex_tasks WHERE id=?", (preview["id"],)).fetchone()[0]
            plan = json.loads(raw)
            target = next(entry for entry in plan["items"] if entry["id"] == item["id"])
            target["prompt_source"] += " many words in the referenced long paragraph" * 30
            db.execute("UPDATE tex_tasks SET plan_json=? WHERE id=?", (json.dumps(plan), preview["id"]))
        for _ in range(2):
            apply(client, path, "retry", ids=[item["id"]], binding=FIRST.model_dump())
            state = wait(client, path)
        assert [part for part, _ in calls[:3]] == [1, 2, 2]
        assert all(ids == [item["id"]] for _, ids in calls)
        assert [receipt["part"] for receipt in state["requests"]] == [part for part, _ in calls]
        stored = next(entry for entry in state["items"] if entry["id"] == item["id"])
        assert stored["revision"] == 1 and stored["tex"].count("验证搜索") > 2
