import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app import db, desktop_tasks as tasks
from app.config import Settings
from app.errors import RequestError
from app.main import create_app
from app.pdf import tex_writer
from test_desktop_tasks import add_job
from test_tex_tasks import MockCatalog, apply, model_reply, tex_path, translated, wait
from test_workspace import insert_papers


def test_remove_restore_batch_keeps_data_and_active_work(tmp_path):
    db.initialize(tmp_path)
    insert_papers(tmp_path, 3)
    settings = Settings(tmp_path)
    catalog = MockCatalog()
    with db.connect(tmp_path) as con:
        con.execute("INSERT INTO import_batches VALUES(1,NULL,'fixture',1,'2026-01-01T00:00:00Z')")
        con.execute("""INSERT INTO import_files(id,batch_id,ordinal,original_name,byte_size,state,stage)
                       VALUES(1,1,1,'sample.pdf',1,'imported','done')""")
        for i in range(25):
            add_job(con, "reading_notes", "succeeded", paper=1)
        add_job(con, "reading_notes", "running", paper=2)
        add_job(con, "reading_notes", "failed", paper=3)
        con.execute("""INSERT INTO tex_tasks(paper_id,source_sha256,plan_json,state)
                       VALUES(1,'fixture','{"items":[]}','compiled')""")

    def change(rows, restore=False):
        return tasks.change_visibility(settings, catalog, tasks.Visibility(
            library=str(tmp_path), records=rows, restore=restore))

    groups = tasks.list_tasks(settings, catalog)
    chosen = groups["attention"] + groups["recent"][:1]
    assert len(chosen) == 3
    with pytest.raises(RequestError):
        change(chosen + groups["running"])
    assert not tasks.list_tasks(settings, catalog, removed=True)["deleted"]
    assert change(chosen)["changed"] == 3
    assert len(tasks.list_tasks(settings, catalog)["recent"]) == 20
    assert not tasks.list_tasks(settings, catalog)["attention"]
    deleted = tasks.list_tasks(settings, catalog, removed=True)["deleted"]
    assert len(deleted) == 3
    with db.connect(tmp_path) as con:
        assert con.execute("SELECT count(*) FROM jobs").fetchone()[0] == 27
        con.execute("UPDATE tex_tasks SET state='queued'")
    assert len(tasks.list_tasks(settings, catalog)["waiting"]) == 1
    assert change([t for t in deleted if t["source"] != "tex"], True)["changed"] == 2
    assert not tasks.list_tasks(settings, catalog, removed=True)["deleted"]
    assert len(tasks.list_tasks(settings, catalog)["attention"]) == 1


def test_regenerate_protects_edits_and_prior_pdf(tmp_path, monkeypatch):
    settings = Settings(tmp_path, doi_enabled=False)
    called = []
    fail = []

    def response(request):
        segments = json.loads(json.loads(request.content)["messages"][1]["content"])["segments"]
        if "tex" in segments[0]:
            return model_reply([dict(id=s["id"], issues=[]) for s in segments])
        called.extend(s["id"] for s in segments)
        if fail and len(called) >= 2:
            return model_reply([])
        return model_reply([translated(s) for s in segments])

    with TestClient(create_app(settings, model_transport=httpx.MockTransport(response), desktop=True,
                               model_connections=MockCatalog())) as client:
        path = tex_path(client)
        root = path[:-4]

        def files():
            return client.get(root + "/reading").json()

        def generate(action):
            info = files()
            command = dict(action=action, fingerprint=info["files"]["original"]["version"], generation=info["generation"])
            r = client.post(root + "/translation", json=command)
            assert r.status_code == 202, r.text
            assert client.post(root + "/translation", json=command).status_code == 409
            return wait(client, path)

        assert not called
        initial = generate("generate")
        assert initial["artifacts"]["draft"]
        first = files()["files"]["draft"]["version"]
        old = client.get(path + "/draft-pdf").content
        assert old.startswith(b"%PDF")
        subjects = [t for t in initial["items"] if t["translate"]]
        manual = subjects[0]
        edited = "人工校订的网络采购与时序依赖研究"
        apply(client, path, "edit", ids=[manual["id"]], revision=manual["revision"], tex=edited)
        pos = dict(page=1, zoom=1.5, scroll=3, horizontal=0, version=first)
        assert client.put(root + "/reading/draft", json=pos).is_success
        called.clear()
        updated = generate("regenerate")
        assert set(called) == {s["id"] for s in subjects[1:]}
        assert next(s for s in updated["items"] if s["id"] == manual["id"])["tex"] == edited
        latest = files()
        second = latest["files"]["draft"]["version"]
        assert first != second and first in {r["version"] for r in latest["history"]}
        assert client.get(root + "/reading/history/" + first).json()["position"]["zoom"] == 1.5
        assert client.get(root + "/reading/history/" + first + "/image").content.startswith(b"\x89PNG")
        assert client.get(root + "/reading/history/" + "0" * 32).status_code == 404
        revisions = [s["revision"] for s in updated["items"]]
        fail.append(True)
        called.clear()
        failed = generate("regenerate")
        assert failed["error"]["code"] == "MODEL_MISSING"
        assert failed["issues"] == updated["issues"]
        assert len(called) < len(subjects) - 1
        with db.connect(tmp_path) as con:
            assert con.execute("SELECT 1 FROM retranslation_items").fetchone()
            assert con.execute("SELECT 1 FROM tex_operations WHERE state='queued'").fetchone()
        assert files()["files"]["draft"]["version"] == second
        assert [s["revision"] for s in failed["items"]] == revisions
        fail.clear()
        with monkeypatch.context() as check:
            verify = tex_writer.tex_quality.verify
            def block(*args, **kw):
                result = verify(*args, **kw)
                result["issues"].append({"code":"PDF_CHECK_FAILED", "page":1, "item_id":None, "message":"test"})
                return result
            check.setattr(tex_writer.tex_quality, "verify", block)
            apply(client,path,"resume")
            failed = wait(client,path)
            assert failed["error"]["code"] == "RETRANSLATION_QUALITY_FAILED"
            assert files()["files"]["draft"]["version"] == second
            assert [s["revision"] for s in failed["items"]] == revisions
        monkeypatch.setattr(tex_writer, "compile_document", lambda *args: (None, "test failure"))
        before = called.copy()
        apply(client,path,"resume")
        failed = wait(client,path)
        assert called == before
        assert failed["error"]["code"] == "TEX_COMPILE_FAILED"
        assert files()["files"]["draft"]["version"] == second
        assert [s["revision"] for s in failed["items"]] == revisions
        assert manual["id"] not in called



def test_reversible_history_survives_backup_and_rejects_active_or_stale_selections(tmp_path):
    from app import desktop_backup

    root = tmp_path / "library"
    db.initialize(root)
    insert_papers(root, 3)
    catalog = MockCatalog()
    settings = Settings(root)
    with db.connect(root) as con:
        con.execute("INSERT INTO import_batches VALUES(1,NULL,'fixture',1,'2026-01-01T00:00:00Z')")
        con.execute("""INSERT INTO import_files(id,batch_id,ordinal,original_name,byte_size,state,stage)
                       VALUES(1,1,1,'sample.pdf',1,'imported','done')""")
        add_job(con, "abstract_translate", "queued", paper=2, control="paused")
        add_job(con, "reading_notes", "queued", paper=3)
        add_job(con, "pdf_import", "waiting_input")
        add_job(con, "reading_notes", "interrupted", paper=1)
        add_job(con, "reading_notes", "succeeded", paper=2)
        con.execute("""INSERT INTO agent_tasks(paper_id,role,state,control)
                       VALUES(1,'translation','failed','cancelled')""")
        con.execute("""INSERT INTO ref_runs(paper_id,fingerprint,input_json,model,state)
                       VALUES(2,'digest','{}','fixture','failed')""")
        con.execute("""INSERT INTO tex_tasks(paper_id,source_sha256,plan_json,state)
                       VALUES(1,'fixture','{"items":[]}','published')""")

    def change(target, rows, restore=False):
        body = tasks.Visibility(library=str(target.data_dir), records=rows, restore=restore)
        return tasks.change_visibility(target, catalog, body)["changed"]

    groups = tasks.list_tasks(settings, catalog)
    rows = [t for group in groups.values() for t in group]
    chosen = [t for t in rows if t["removable"]]
    assert {t["status"] for t in chosen} == {"interrupted", "succeeded", "cancelled", "failed", "published"}
    protected = [t for t in rows if not t["removable"]]
    assert {t["status"] for t in protected} == {"queued", "paused", "waiting_input"}
    for blocked in protected + [chosen[0] | {"created_at": "stale"}]:
        with pytest.raises(RequestError):
            change(settings, [chosen[-1], blocked])
        assert not tasks.list_tasks(settings, catalog, removed=True)["deleted"]
    assert change(settings, chosen) == 5
    archive = tmp_path / "removed.zip"
    desktop_backup.create(root, archive)
    desktop_backup.restore(archive, tmp_path, "recovered")
    copy = Settings(tmp_path / "recovered")
    deleted = tasks.list_tasks(copy, catalog, removed=True)["deleted"]
    assert {t["source"] for t in deleted} == {"agent", "audit", "tex", "job"}
    assert change(copy, deleted, restore=True) == 5
    assert tasks.list_tasks(copy, catalog) == groups
    assert len(tasks.list_tasks(settings, catalog, removed=True)["deleted"]) == 5

def test_unlimited_retranslation_confirmed_after_legacy_cap(tmp_path,monkeypatch):
    monkeypatch.setattr(tex_writer,"preflight",lambda:None)
    calls=[]
    def reply(request):
        segments=json.loads(json.loads(request.content)["messages"][1]["content"])["segments"]
        calls.append(len(segments))
        return model_reply([translated(s) for s in segments])
    with TestClient(create_app(Settings(tmp_path,doi_enabled=False),desktop=True,
            model_connections=MockCatalog(),model_transport=httpx.MockTransport(reply))) as c:
        path=tex_path(c)
        c.post(path).raise_for_status()
        apply(c,path,"budget",input_rate=2,output_rate=4,cost_limit=.000001)
        state=c.get(path).json()
        info=c.get(path[:-4]+"/reading").json()
        body=dict(action="regenerate",fingerprint=info["files"]["original"]["version"],
                  generation=state["generation"],cost_limit=None)
        q=c.post(path+"/quote",json=body).json()
        assert q["cost_limit"] is None and q["input_rate"]==2
        assert c.get(path).json()["cost_limit"]==.000001 and not calls
        url=path[:-4]+"/translation"
        apply(c,path,"budget",cost_limit=.000002)
        assert c.post(url,json=body|dict(quote=q["quote"])).status_code==409
        q=c.post(path+"/quote",json=body).json()
        c.post(url,json=body|dict(quote=q["quote"])).raise_for_status()
        result=wait(c,path)
        assert result["cost_limit"] is None and result["output_rate"]==4
        assert len(calls)==q["batches"] and max(calls)>1
        assert result["usage"]["retry"]["api"]["requests"]==len(calls)
