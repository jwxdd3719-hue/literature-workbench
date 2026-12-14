import sys

import pytest
from fastapi.testclient import TestClient

from app import agent_tasks, db, desktop_tasks, imports
from app.config import Settings
from app.desktop_server import desktop_app
from app.errors import RequestError
from app.model_connections import ModelBinding
from app.tex_tasks import binding_json
from test_tex_tasks import MockCatalog
from test_workspace import insert_papers


def add_job(connection, kind, state, *, file=1, paper=None, error=None, control="", **fields):
    values = {"type": kind, "status": state, "import_file_id": file, "paper_id": paper,
              "error_code": error, "control": control} | fields
    return connection.execute(
        f"INSERT INTO jobs({','.join(values)}) VALUES({','.join('?' for _ in values)})",
        tuple(values.values()),
    ).lastrowid


def test_summary_groups_counts_and_current_actions(tmp_path):
    db.initialize(tmp_path)
    insert_papers(tmp_path, 3)
    (tmp_path / "staging/retry.pdf").write_bytes(b"fixture")
    (tmp_path / "exports/snapshots/1.json").write_text("{}")
    binding = ModelBinding(connection_id="review", version=1, model="mock")
    with db.connect(tmp_path) as connection:
        connection.execute("INSERT INTO import_batches VALUES(1,NULL,'fixture',3,'2026-01-01T00:00:00Z')")
        connection.executemany(
            """INSERT INTO import_files(id,batch_id,ordinal,original_name,byte_size,state,stage,error_code,staging_relpath)
               VALUES(?,1,?,?,1,?,'parse_pdf',?,?)""",
            [(1, 1, "new.pdf", "needs_decision", None, None),
             (2, 2, "retry.pdf", "failed", "PDF_PARSE_TIMEOUT", "staging/retry.pdf"),
             (3, 3, "ocr.pdf", "failed", "OCR_REQUIRED", "staging/ocr.pdf")],
        )
        confirm = add_job(connection, "pdf_import", "waiting_input")
        earlier = add_job(connection, "pdf_import", "failed", file=2, error="PDF_PARSE_FAILED")
        current = add_job(connection, "pdf_import", "failed", file=2, error="PDF_PARSE_TIMEOUT")
        ocr = add_job(connection, "pdf_import", "failed", file=3, error="OCR_REQUIRED")
        paused = add_job(connection, "abstract_translate", "queued", paper=1, control="paused")
        running = add_job(connection, "reading_notes", "running", paper=1)
        queued = add_job(connection, "reading_notes", "queued", paper=2)
        legacy = add_job(connection, "body_translate", "queued", paper=2)
        doi = add_job(connection, "doi_verify", "partial", paper=1, error="DOI_TIMEOUT")
        retry_wait = add_job(connection, "doi_verify", "waiting_retry", paper=2)
        connection.execute("""INSERT INTO doi_job_items(job_id,state,error_code)
                              VALUES(?,'retry_wait','DOI_RATE_LIMITED')""", (retry_wait,))
        ref = connection.execute("""INSERT INTO paper_references(
            source_paper_id,ordinal,raw_citation,locations_json,parse_state,issue_codes_json
        ) VALUES(1,1,'sample','[]','ready','[]')""").lastrowid
        connection.execute("INSERT INTO doi_job_items(job_id,state) VALUES(?,'done')", (doi,))
        connection.execute("INSERT INTO doi_job_items(job_id,reference_id,state) VALUES(?,?,'failed')", (doi, ref))
        connection.execute("""INSERT INTO exports(id,options_json,snapshot_relpath,status)
                              VALUES(1,'{"paper_ids":[1,2]}','exports/snapshots/1.json','partial')""")
        connection.execute("""INSERT INTO export_files(export_id,path,kind,state) VALUES
                              (1,'index.csv','index','ready'),(1,'note.md','note','failed'),(1,'out.zip','archive','pending')""")
        export = add_job(connection, "export", "partial", file=None, error="EXPORT_RENDER_FAILED", export_id=1)
        old_agent = connection.execute("""INSERT INTO agent_tasks(paper_id,role,state,created_at)
                        VALUES(1,'retrieval','failed','2026-12-11T01:00:00Z')""").lastrowid
        new_agent = connection.execute("""INSERT INTO agent_tasks(paper_id,role,state)
                        VALUES(1,'retrieval','failed')""").lastrowid
        connection.execute("INSERT INTO agent_tasks(paper_id,role,include_body) VALUES(3,'translation',1)")
        add_job(connection, "abstract_translate", "queued", paper=3, translation_agent_id=new_agent)
        for _ in range(24):
            add_job(connection, "organize_paper", "succeeded", paper=2, created_at="2026-01-01T00:00:00Z")
        plan = db.dump({"items": [{"id": "source", "translate": True}, {"id": "missing", "translate": True},
                                  {"id": "formula", "translate": False}]})
        connection.executemany(
            """INSERT INTO tex_tasks(id,paper_id,source_sha256,plan_json,state,error_code,translation_binding)
               VALUES(?,?,'fixture',?,?,?,?)""",
            [(1, 1, plan, "paused", "TEX_INTERRUPTED", binding_json(binding)),
             (2, 2, plan, "compiled", None, None), (3, 3, plan, "published", None, None)],
        )
        connection.execute("INSERT INTO tex_operations(task_id,kind,remaining_json) VALUES(1,'translation','[\"missing\"]')")
        connection.execute("""INSERT INTO tex_items VALUES
                              (1,'source',0,1,'translated'),(1,'missing',1,0,'missing'),(1,'formula',2,2,'edited')""")
        connection.execute("""INSERT INTO tex_issues(task_id,origin,code,message)
                              VALUES(1,'review','number','请核对数字')""")

    catalog = MockCatalog()
    settings = Settings(tmp_path)
    groups = desktop_tasks.list_tasks(settings, catalog)
    with db.connect(tmp_path) as connection:
        queries = []
        connection.set_trace_callback(queries.append)
        counts = desktop_tasks.activity(connection, settings, catalog)
        assert counts == {key: len(group) for key, group in groups.items() if key != "recent"}
        assert not any("json_each(t.plan_json" in query for query in queries)
    attention = {(item["source"], item["id"]): item for item in groups["attention"]}
    assert [item["id"] for item in groups["running"]] == [running]
    waiting = {item["id"]: item for item in groups["waiting"]}
    assert set(waiting) == {queued, retry_wait}
    assert waiting[retry_wait]["error"]["code"] == "DOI_RATE_LIMITED"
    assert waiting[retry_wait]["progress"] == {"done": 0, "total": 1, "unit": "doi"}
    assert attention["job", confirm]["href"] == "/import?batch=1"
    assert attention["job", confirm]["title"] == "new.pdf"
    assert attention["job", current]["actions"] == ["retry"]
    assert attention["job", ocr]["actions"] == []
    assert attention["agent", new_agent]["actions"] == ["retry"]
    assert attention["job", doi]["progress"] == {"done": 2, "total": 2, "unit": "doi"}
    assert attention["job", export]["progress"] == {"done": 1, "total": 3, "unit": "files"}
    assert attention["job", export]["paper_count"] == 2
    assert attention["job", export]["actions"] == ["open", "retry"]
    assert attention["tex", 2]["actions"] == ["open"]
    assert set(attention) == {("job", j) for j in (confirm, current, ocr, doi, export)} | {("agent", new_agent), ("tex", 2)}
    paused_items = {(item["source"], item["id"]): item for item in groups["paused"]}
    assert paused_items["job", paused]["control"]["actions"] == ["resume", "cancel"]
    tex = paused_items["tex", 1]
    assert tex["actions"] == ["resume"] and tex["stage"] == "translation"
    assert tex["progress"] == {"done": 1, "total": 2, "unit": "segments"}
    assert tex["unconfirmed"] == 1 and tex["error"]["code"] == "TEX_INTERRUPTED"
    assert tex["href"] == "/desktop/papers/1?focus=tex"
    assert len(groups["recent"]) == 20
    recent = {(item["source"], item["id"]): item for item in groups["recent"]}
    assert recent["job", earlier]["actions"] == recent["agent", old_agent]["actions"] == []
    assert recent["tex", 3]["status"] == "published"
    assert ("job", legacy) not in recent
    assert [item["created_at"] for item in groups["recent"]] == sorted(
        (item["created_at"] for item in groups["recent"]), reverse=True
    )

    catalog.removed.add(binding)
    no_doi = desktop_tasks.list_tasks(Settings(tmp_path, doi_enabled=False), catalog)["attention"]
    by_key = {(item["source"], item["id"]): item for item in no_doi}
    assert by_key["tex", 1]["status"] == "needs_rebind" and by_key["tex", 1]["actions"] == ["open"]
    assert by_key["job", doi]["actions"] == []
    with pytest.raises(RequestError, match="没有可重试"):
        imports.retry(tmp_path, earlier, None)
    (tmp_path / "exports/snapshots/1.json").unlink()
    (tmp_path / "staging/retry.pdf").unlink()
    unavailable = {item["id"]: item for item in desktop_tasks.list_tasks(settings, catalog)["attention"]
                   if item["source"] == "job"}
    assert unavailable[export]["error"]["code"] == "EXPORT_SNAPSHOT_UNAVAILABLE"
    assert unavailable[export]["actions"] == ["open"] and unavailable[current]["actions"] == []
    with pytest.raises(RequestError, match="没有可重试"):
        imports.retry(tmp_path, current, None)
    with pytest.raises(RequestError, match="最新"):
        agent_tasks.start(tmp_path, agent_tasks.AgentSelection(
            paper_ids=[1], translation=False, retry_task_id=old_agent,
        ))
    agent_tasks.start(tmp_path, agent_tasks.AgentSelection(paper_ids=[1], translation=False, retry_task_id=new_agent))
    with pytest.raises(RequestError, match="最新"):
        agent_tasks.start(tmp_path, agent_tasks.AgentSelection(
            paper_ids=[1], translation=False, retry_task_id=new_agent,
        ))


@pytest.mark.skipif(sys.platform != "win32", reason="Windows desktop credential manager")
def test_desktop_routes_open_library_and_keep_exit_status(tmp_path):
    root = tmp_path / "library"
    host = "http://127.0.0.1"
    with TestClient(desktop_app(tmp_path / "profile", "fixture"), base_url=host) as client:
        assert client.get("/desktop/api/tasks").status_code == 403
        assert client.get("/desktop/connect?session=fixture").status_code == 200
        assert client.get("/desktop/api/tasks").json() == {"library": None, "groups": {}}
        page = client.get("/desktop/tasks")
        assert page.status_code == 200 and 'id="nav-tasks"' in page.text
        assert 'id="library-tasks"' not in page.text
        response = client.post("/desktop/api/library", json={"path": str(root), "create": True}, headers={"Origin": host})
        assert response.status_code == 200, response.text
        groups = client.get("/desktop/api/tasks").json()["groups"]
        assert list(groups) == ["running", "waiting", "attention", "paused", "recent"]
        assert not any(groups.values())
        assert {"active", "held", "agents", "tex_tasks"} <= set(client.get("/desktop/api/status").json())
        assert 'href="/desktop/tasks"' in client.get("/import").text
        assert 'href="/desktop/tasks"' in client.get("/exports").text
