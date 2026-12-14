import json
import os
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app import db, desktop_backup, tex_tasks, translation_trace as trace
from app.config import Settings
from app.main import create_app
from app.pdf import tex_writer
from test_research_core import old, insert_papers
from test_tex_tasks import MockCatalog, tex_path, apply, translated, model_reply, wait


def test_migrate_39_and_restore(tmp_path, monkeypatch):
    root, migrations = old(tmp_path, monkeypatch, 27)
    insert_papers(root,1)
    ids = [str(k) for k in range(1,263)]
    saved = set(ids[:19])-{"4","13","15","16"}
    with db.connect(root) as c:
        c.execute("INSERT INTO tex_tasks(paper_id,source_sha256,plan_json,state) SELECT 1,sha256,'{}','paused' FROM papers WHERE id=1")
        c.execute("INSERT INTO tex_operations(id,task_id,kind,remaining_json) VALUES(39,1,'retry',?),(40,1,'compile','[]')",
                  (json.dumps([i for i in ids if i not in saved]),))
        for k in ids:
            c.execute("INSERT INTO tex_items VALUES(1,?,?,0,'missing')",(k,int(k)))
            c.execute("INSERT INTO retranslation_items VALUES(1,?,0,39,40,?)",(k,"中文" if k in saved else None))
        for group in (ids[:2],ids[2:19]):
            c.execute("""INSERT INTO tex_usage(task_id,operation_id,phase,binding_json,scope_json,reserved_input,reserved_output)
                         VALUES(1,39,'retry','{}',?,30,50)""",(json.dumps(group),))
    desktop_backup.create(root,tmp_path/"before.zip")
    db.initialize(root)
    db.initialize(root)
    with db.connect(root) as c:
        stages=tex_tasks.staged_info(c,1)
        assert [k for k,v in stages.items() if v["state"]=="failed"]==["4","13","15","16"]
        assert stages["4"]["reasons"]==["历史原因不完整，证据不足"]
        assert tex_tasks.recovery_info(c,1)["unsent_count"]==243
        assert c.execute("SELECT count(tex) FROM retranslation_items").fetchone()[0]==15
        assert not c.execute("PRAGMA foreign_key_check").fetchall()
    desktop_backup.restore(tmp_path/"before.zip",tmp_path,"rollback")
    with monkeypatch.context() as m:
        m.setattr(db,"ROOT",migrations.parent)
        db.initialize(tmp_path/"rollback")
        with db.connect(tmp_path/"rollback") as c:
            assert c.execute("PRAGMA user_version").fetchone()[0]==27
            assert c.execute("SELECT count(tex) FROM retranslation_items").fetchone()[0]==15
            assert c.execute("SELECT count(*) FROM tex_usage").fetchone()[0]==2


@pytest.mark.parametrize("fault",["denied","full","timeout","duplicate","interrupted"])
def test_trace_failures(tmp_path,monkeypatch,fault):
    calls=[]
    settings=Settings(tmp_path,doi_enabled=False)
    monkeypatch.setattr(tex_writer,"preflight",lambda: None)
    original=trace.project
    def projection(settings,run):
        if fault=="denied":
            raise PermissionError
        if fault=="full" and calls:
            raise OSError(28,"disk full")
        original(settings,run)
    monkeypatch.setattr(trace,"project",projection)
    def respond(r):
        data=json.loads(r.content)
        segments=json.loads(data["messages"][1]["content"])["segments"]
        calls.append(segments)
        if fault=="timeout":
            raise httpx.ReadTimeout("sk-test-secret")
        entries=[translated(s) for s in segments]
        if fault in ("duplicate","interrupted"):
            entries.append(entries[0])
        response=model_reply(entries)
        response.headers["x-request-id"]="sk-test-secret"
        return response
    def client():
        return TestClient(create_app(settings,desktop=True,model_connections=MockCatalog(),model_transport=httpx.MockTransport(respond)))
    with client() as c:
        path=tex_path(c)
        c.post(path).raise_for_status()
        apply(c,path,"start")
        state=wait(c,path)
        assert len(calls)==int(fault!="denied")
        if fault in ("full","denied"):
            assert state["error"]["code"]=="TEX_TRACE_FAILED"
        if fault=="full":
            assert all(i["tex"] for i in state["items"] if i["id"] in {s["id"] for s in calls[0]})
        run=state["runs"][0]
        url=path+"/trace/"+run
        result=c.get(url)
        result.raise_for_status()
        assert "sk-test-secret" not in result.text and "mock-key" not in result.text and "procurement" not in result.text
        assert "中文段落" not in c.get(url+"?export=true").text
        if fault=="timeout":
            assert '"timeout":"read"' in result.text and "结果未知" in result.text
        if fault=="duplicate":
            assert "DUPLICATE" in result.text
    monkeypatch.setattr(trace,"project",original)
    if fault=="interrupted":
        with db.connect(tmp_path) as con:
            con.execute("DELETE FROM translation_events WHERE run=? AND kind='finish'",(run,))
            con.execute("UPDATE tex_tasks SET state='running'")
    with client() as c:
        assert len(calls)==int(fault!="denied")
        original(settings,run)
        original(settings,run)
        data=[json.loads(l) for l in (trace.folder(settings)/run/"events.jsonl").read_text(encoding="utf8").splitlines()]
        assert len(set(e["seq"] for e in data))==len(data)
        if fault=="interrupted":
            assert data[-1]["event"]=="interrupted"


def test_private_retention(tmp_path):
    from app import translation_private as vault
    import time
    settings=Settings(tmp_path,diagnostics_dir=tmp_path/"diagnostics"/"translation")
    run="a"*32
    vault.retain(settings,run,dict(id="test",page=1),"synthetic-private",None)
    path=vault.files(settings,run)[0]
    assert b"synthetic-private" not in path.read_bytes()
    assert vault.read(settings,run,False)[0]["candidate"]=="synthetic-private"
    os.utime(path,(time.time()-90000,)*2)
    assert not vault.files(settings,run) and not path.exists()
    vault.retain(settings,run,dict(id="test",page=1),"synthetic-private",None)
    assert not vault.read(settings,run,True) and not vault.files(settings,run)


def test_pdf_roundtrip(tmp_path):
    import pymupdf
    import shutil
    refs=["网络研究的分章翻译控制","对采购与时间依赖关系的讨论。","[[LW0001]] 引言",
          "本段简要介绍该网络及其目标。","对方选择一条兼容的连接并就价格达成一致。",
          "[[LW0001]] 分析","本节在受控环境中评估这一结果。","[[LW0001]] 结论","证据支持本例的最终论断。"]
    calls=[]
    def respond(r):
        payload=json.loads(r.content)
        data=json.loads(payload["messages"][1]["content"])
        assert "统计显著性" in payload["messages"][0]["content"]
        calls.extend(data["segments"])
        return model_reply([dict(id=i["id"],tex=reference[i["id"]]) for i in data["segments"]])
    with TestClient(create_app(Settings(tmp_path,doi_enabled=False),desktop=True,model_connections=MockCatalog(),
                               model_transport=httpx.MockTransport(respond))) as c:
        path=tex_path(c)
        plan=c.post(path).json()
        items=[i for i in plan["items"] if i["translate"]]
        reference={i["id"]:ref for i,ref in zip(items,refs,strict=True)}
        apply(c,path,"start")
        result=wait(c,path)
        assert [i["id"] for i in calls]==list(reference)
        assert [i["source"] for i in calls]==[i["prompt_source"] for i in items]
        assert [i["tex"] for i in result["items"] if i["translate"]]==refs
        folder=Path(os.environ.get("RC9_RUN",tmp_path))/"pair-pdf"
        folder.mkdir(exist_ok=True)
        shutil.copyfile(tmp_path/"pdfs"/"1.pdf",folder/"source.pdf")
        pdf=tmp_path/"tex-artifacts"/str(plan["id"])/result["readable"]/"translation.pdf"
        shutil.copyfile(pdf,folder/"translation.pdf")
        with pymupdf.open(pdf) as doc:
            text="".join("".join(p.get_text() for p in doc).split())
        (folder/"review.json").write_text(json.dumps(dict(inputs=calls,reference=reference,output=text,
            review=result["semantic_review"]),ensure_ascii=False,indent=2),encoding="utf8")
        positions=[text.index(t.replace("[[LW0001]] ","").rstrip("。")) for t in refs]
        assert positions==sorted(positions)
