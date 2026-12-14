import io
import json
import sqlite3
import shutil
import zipfile
import pytest
from fastapi.testclient import TestClient
from app import db, research, review_tasks, desktop_backup, library, organization
from app.config import ROOT, Settings
from app.errors import RequestError
from app.main import create_app
from app.research_import import preview
from test_workspace import insert_papers, seed_translation
from test_desktop_tasks import add_job


def old(tmp_path,monkeypatch,version=14):
    base=tmp_path/"schema"
    migrations=base/"migrations"
    migrations.mkdir(parents=True)
    for f in (ROOT/"migrations").glob("*.sql"):
        if int(f.name[:3])<=version:
            shutil.copyfile(f,migrations/f.name)
    root=tmp_path/"library"
    with monkeypatch.context() as patch:
        patch.setattr(db,"ROOT",base)
        db.initialize(root)
    return root,migrations


@pytest.mark.parametrize("version",[9,11,14])
def test_upgrade(tmp_path,monkeypatch,version):
    root,_=old(tmp_path,monkeypatch,version)
    insert_papers(root,8)
    seed_translation(root)
    with db.connect(root) as c:
        c.execute("INSERT INTO categories(id,name,normalized_name) VALUES(7,'A','a'),(8,'B','b')")
        c.execute("UPDATE categories SET active=0 WHERE id=8")
        rows=[(7,'user',1),(None,'user',1),(7,'ai',0),(7,None,0),(8,'user',1),(None,'ai',0),(None,None,0),(None,None,1)]
        c.executemany("UPDATE papers SET category_id=?,category_source=?,category_confirmed=?,tags_confirmed=1 WHERE id=?",
                      [(*r,i) for i,r in enumerate(rows,1)])
        organization.replace_tags(c,1,["旧标签"],"user")
        c.execute("INSERT INTO import_batches VALUES(1,NULL,'fixture',1,'2026-01-01T00:00:00Z')")
        c.execute("""INSERT INTO import_files(id,batch_id,ordinal,original_name,byte_size,state,stage,paper_id)
                     VALUES(1,1,1,'a.pdf',1,'imported','done',1)""")
        for i,status in enumerate(("queued","waiting_retry","running","succeeded"),1):
            c.execute("INSERT INTO jobs(type,status,import_file_id,paper_id) VALUES('organize_paper',?,1,?)",(status,i))
    from app.research_preflight import inspect_copy
    prior=inspect_copy(root,15)
    before=[f.read_bytes() for f in sorted((root/"pdfs").glob("*"))]
    db.initialize(root)
    db.initialize(root)
    with db.connect(root) as c:
        assert [r[0] for r in c.execute("SELECT mode FROM research_state ORDER BY paper")]==[
            "legacy","cleared","legacy","legacy","legacy","historic","historic","hold"]
        assert [r[:] for r in c.execute("SELECT category_id,category_source,category_confirmed FROM papers ORDER BY id")]==rows
        assert c.execute("SELECT count(*) FROM paper_tags").fetchone()[0]==1
        assert c.execute("SELECT text_zh FROM translation_revisions").fetchone()[0]=="人工校订"
        assert c.execute("SELECT count(*) FROM legacy_job_holds").fetchone()[0]==3
        assert c.execute("SELECT reason FROM legacy_job_holds WHERE prior='running'").fetchone()[0]=="unknown"
        assert c.execute("SELECT count(*) FROM jobs WHERE status='succeeded'").fetchone()[0]==1
        assert c.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
        assert not c.execute("PRAGMA foreign_key_check").fetchall()
        review_tasks.isolate_legacy(c)
        review_tasks.enqueue_review(c,1,1)
        assert c.execute("SELECT count(*) FROM jobs WHERE type='organize_paper'").fetchone()[0]==4
    with pytest.raises(RequestError):
        review_tasks.retry_review(root,1,None)
    current=inspect_copy(root,31)
    assert all(current[k]==prior[k] for k in ("files","legacy","categories","paper_tags","translations"))
    assert before==[f.read_bytes() for f in sorted((root/"pdfs").glob("*"))]


def test_fault(tmp_path,monkeypatch):
    root,migrations=old(tmp_path,monkeypatch)
    monkeypatch.setattr(db,"ROOT",migrations.parent)
    sql=next((ROOT/"migrations").glob("015*")).read_text("utf8")
    (migrations/"015_fault.sql").write_text(sql+"\nINVALID;",encoding="utf8")
    with pytest.raises(sqlite3.OperationalError):
        db.initialize(root)
    with db.connect(root) as c:
        assert c.execute("PRAGMA user_version").fetchone()[0]==14
        assert not c.execute("SELECT 1 FROM sqlite_master WHERE name='research_nodes'").fetchone()
    (migrations/"015_fault.sql").write_text(sql,encoding="utf8")
    (migrations/"016_fault.sql").write_text("CREATE TABLE wrong(x); INVALID;",encoding="utf8")
    with pytest.raises(sqlite3.OperationalError):
        db.initialize(root)
    with db.connect(root) as c:
        assert c.execute("PRAGMA user_version").fetchone()[0]==15
        assert not c.execute("SELECT 1 FROM sqlite_master WHERE name='wrong'").fetchone()
        c.execute("PRAGMA user_version=99")
    with pytest.raises(RuntimeError):
        db.initialize(root)


def test_terms_and_clear(tmp_path):
    db.initialize(tmp_path)
    insert_papers(tmp_path,2)
    with db.connect(tmp_path) as c:
        rows=[{"path":[d,"网络","风险","恢复"]} for d in ["甲","乙"]]
        research.publish(c,{},{"rows":rows})
        tree=research.nodes(c)
        research.publish(c,tree,{"rows":rows})
        assert c.execute("SELECT max(id) FROM research_versions").fetchone()[0]==1
        terms=[n for n in tree.values() if n["level"]==3]
        links=[dict(topic=n["parent"],role="core" if i==0 else "related",terms=[n["id"]]) for i,n in enumerate(terms)]
        research.assign(c,tree,1,1,dict(rev=0,links=links))
        with pytest.raises(RequestError):
            research.assign(c,tree,1,1,dict(rev=0,links=[]))
        links[0]["terms"]=[]
        a=research.assign(c,tree,1,1,dict(rev=1,links=links))
        assert a["excluded"]==[terms[0]["id"]]
        assert a["links"][1]["labels"]==["恢复"]
        assert research.assign(c,tree,1,2,dict(rev=0,links=[],facetsOnly=True,facets={"method":["博弈论"]}))["mode"]=="open"
        assert research.assign(c,tree,1,2,dict(rev=1,links=[]))["mode"]=="cleared"
        assert research.assign(c,tree,1,2,dict(rev=2,links=[],release=True))["mode"]=="open"
        assert not c.execute("SELECT * FROM paper_tags").fetchall()
    for term,total in zip(terms,[0,1]):
        assert library.list_papers(tmp_path,research_filter=json.dumps({"terms":[term["id"]]}))["total"]==total
    domains=[k for k,n in tree.items() if not n["level"]]
    assert library.list_papers(tmp_path,research_filter=json.dumps({"topics":domains,"all":True}))["total"]==1
    assert library.list_papers(tmp_path,category_id="uncategorized")["total"]==1


def test_session_and_constraints(tmp_path):
    base="/api/v1/research"
    for i in range(2):
        root=tmp_path/str(i)
        with TestClient(create_app(Settings(root,doi_enabled=False))) as client:
            insert_papers(root,1)
            if i:
                assert client.post(base,json=cmd).status_code==409
            cmd=dict(action="publish",session=client.get(base).json()["session"],version=0,rows=[{"path":["A","B"]},{"path":["A","C"]}])
            assert client.post(base,json=cmd).status_code==200
            assert client.post(base,json=cmd).status_code==409
            topics=[n["id"] for n in client.get(base).json()["nodes"] if n["level"]==1]
            invalid=dict(cmd,action="assign",version=1,paper=1,rev=0,links=[dict(topic=t,role="core") for t in topics])
            assert client.post(base,json=invalid).status_code==422
            assert client.patch("/api/v1/papers/1/organization",json={"expected_version":0,"category_id":None}).status_code==409
            with db.connect(root) as c:
                assert not research.state(c,1)["links"]


def test_import_formats():
    assert preview(b"# A\n## B\n### C\n#### D\n##### E","md")[-1]["error"]
    assert preview(b"A\n\tB\n  C","txt")[-1]["error"]
    assert preview(b"A,B,,D","csv")[0]["error"]
    buf=io.BytesIO()
    with zipfile.ZipFile(buf,"w") as z:
        z.writestr("xl/worksheets/sheet1.xml",'<worksheet><sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>A</t></is></c></row><row r="2"><c r="A2"><f>1+1</f></c></row></sheetData></worksheet>')
    rows=preview(buf.getvalue(),"xlsx")
    assert rows[0]["path"]==["A"] and rows[1]["error"]


def test_rc2_exchange_and_templates(tmp_path):
    with TestClient(create_app(Settings(tmp_path, doi_enabled=False))) as client:
        url = "/api/v1/research"
        values = client.get(url).json()
        attrs = {"定义": "定义", "研究边界": "边界", "判断规则": "规则", "外部编号": "example-12"}
        rows = [
            {"path": ["甲", "风险", "恢复"], "attrs": attrs, "active": 0},
            {"path": ["乙", "风险", "恢复"]},
        ]
        client.post(url, json={"action": "publish", "version": values["version"],
                               "session": values["session"], "rows": rows}).raise_for_status()
        expected = {("甲", "风险", "恢复"), ("乙", "风险", "恢复")}
        for fmt in ("json", "csv", "xlsx", "md", "txt"):
            response = client.get(url + "/export", params={"fmt": fmt})
            response.raise_for_status()
            if fmt == "xlsx":
                assert response.headers["content-disposition"].endswith('.xlsx"')
                exported = response.content
            elif fmt == "json":
                exported = response.content
            else:
                exported = response.json().encode()
            parsed = preview(exported, fmt)
            assert not [row for row in parsed if row["error"]]
            assert {tuple(row["path"]) for row in parsed if len(row["path"]) == 3} == expected
            restored = next(row for row in parsed if row["path"] == ["甲", "风险", "恢复"])
            if fmt in ("json", "csv", "xlsx"):
                assert restored["attrs"] == attrs and not restored["active"]
        assert not preview(client.get(url + "/export?fmt=blank").content, "xlsx")
        assert len(preview(client.get(url + "/export?fmt=example").content, "xlsx")) == 2
        from app.research_import import write_workbook
        literal = {"path": ["=1+1"], "active": 1, "attrs": {}}
        assert preview(write_workbook([literal]), "xlsx")[0]["path"] == literal["path"]
        with db.connect(tmp_path) as c:
            assert not c.execute("SELECT * FROM research_links").fetchall()
            assert not c.execute("SELECT * FROM research_calls").fetchall()


def test_rc2_upgrade_inflight_and_restore(tmp_path, monkeypatch):
    from app import research_insights, research_review
    from app.research_preflight import inspect_copy
    root, _ = old(tmp_path, monkeypatch, 18)
    insert_papers(root, 1)
    with db.connect(root) as c:
        research.publish(c, {}, {"rows": [{"path": ["甲", "风险"]}]})
        tree = research.nodes(c)
        domain, topic = tree
        previous = research.state(c,1)
        research.assign(c, tree, 1, 1, {"rev": 0, "links": [{"topic": topic, "role": "core"}]})
        c.execute("UPDATE research_state SET automatic=1 WHERE paper=1")
        historical_review = c.execute("INSERT INTO research_reviews(action) VALUES('auto')").lastrowid
        c.execute("INSERT INTO research_calibration VALUES(?,'fixture',1,200,200,0,.98,.2,1,0)", (domain,))
        c.execute("""INSERT INTO research_runs(id,kind,status,total,binding,version)
                     VALUES(1,'classify','running',1,'fixture',1)""")
        c.execute("INSERT INTO research_calls(id,fingerprint,run,state,reserve) VALUES('call','fp',1,'sending',20000)")
        c.execute("INSERT INTO research_items(run,paper,fingerprint,state,call) VALUES(1,1,'item','sending','call')")
        c.execute("INSERT INTO research_quotes(id,revoked) VALUES('quote',0)")
        c.execute("INSERT INTO research_grants(id,token) VALUES(1,'legacy')")
        c.execute("INSERT OR REPLACE INTO research_queue(paper,pending,auto_token) VALUES(1,1,'legacy')")
        saved = research.state(c,1)
        c.execute("""INSERT INTO research_decisions(batch,paper,before_json,after_json,action)
            VALUES(?,1,?,?,'auto')""", (historical_review,db.dump([previous,"pending"]),db.dump(saved)))
    before = inspect_copy(root,31)
    archive = tmp_path / "synthetic-018.zip"
    desktop_backup.create(root, archive)
    desktop_backup.restore(archive, tmp_path, "restored-018")
    restored = tmp_path / "restored-018"
    assert inspect_copy(root,31) == before
    for path in (root, restored):
        db.initialize(path)
        db.initialize(path)
        assert inspect_copy(path,31)["files"] == before["files"]
        with db.connect(path) as c:
            assert c.execute("PRAGMA user_version").fetchone()[0] == 31
            assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert not c.execute("PRAGMA foreign_key_check").fetchall()
            assert research.state(c,1) == saved
            assert tuple(c.execute("SELECT state,reserve FROM research_calls").fetchone()) == ("unknown",20000)
            assert c.execute("SELECT state FROM research_items").fetchone()[0] == "unknown"
            assert tuple(c.execute("SELECT status,revoked FROM research_runs").fetchone()) == ("cancelled",1)
            assert tuple(c.execute("SELECT enabled,frozen FROM research_calibration").fetchone()) == (0,1)
            assert c.execute("SELECT revoked FROM research_quotes").fetchone()[0] == 1
            assert not c.execute("SELECT * FROM research_grants").fetchall()
            assert c.execute("SELECT auto_token FROM research_queue").fetchone()[0] is None
            assert c.execute("SELECT action FROM research_reviews").fetchone()[0] == "auto"
    class NoReplay:
        def automatic(self, ids, token):
            pytest.fail("旧自动任务不能重新派发")

    research_review.tick(restored, NoReplay())
    with db.connect(restored) as c:
        with pytest.raises(RequestError):
            research_insights.example(c,{"paper":1,"rev":saved["rev"],"op":"add"})
        corrected=research.assign(c,tree,1,1,{"rev":saved["rev"],"links":[]})
    reply=research_review.review(restored,{"version":1,"decision":"undo","batch":historical_review})
    assert not reply["applied"] and reply["skipped"]==[{"paper":1,"reason":"有新的人工编辑"}]
    with db.connect(restored) as c:
        assert research.state(c,1)==corrected and corrected["mode"]=="cleared"
        assert tuple(c.execute("SELECT state,reserve FROM research_calls").fetchone())==("unknown",20000)
        assert not c.execute("SELECT 1 FROM research_examples").fetchone()


def test_rc2_exchange_three_way_and_stale_preview(tmp_path):
    from app.research_import import write_workbook
    root = tmp_path/"first"
    url = "/api/v1/research"
    with TestClient(create_app(Settings(root,doi_enabled=False))) as client:
        session = client.get(url).json()["session"]
        def send(action, **values):
            return client.post(url,json={"action":action,"session":session,**values})
        send("publish",version=0,rows=[
            {"path":["甲","旧名"],"attrs":{"定义":"旧定义","研究边界":"旧边界"}},
            {"path":["甲","保留"]},{"path":["乙"]}]).raise_for_status()
        exported = client.get(url+"/export").json()["rows"]
        prior = next(row for row in exported if row["path"] == ["甲","旧名"])
        number = prior["exchange"]["id"]
        topic = next(row for row in client.get(url).json()["nodes"] if row["name"] == "旧名")
        def preview_file(rows):
            return client.post(url+"/preview?fmt=xlsx&tracked=true",files={
                "file":("file.xlsx",write_workbook(rows))}).json()
        competing = prior | {"attrs":prior["attrs"] | {"定义":"文件定义"}}
        draft = preview_file([competing])
        send("publish",version=1,changes=[topic | {"attrs":topic["attrs"] | {"定义":"库定义"}}]).raise_for_status()
        assert send("publish-import",version=2,token=draft["token"],digest=draft["digest"],
                    lines=[2]).status_code == 409
        conflict = preview_file([competing])
        assert "同时修改" in conflict["rows"][0]["error"]
        rename = prior | {"path":["甲","新名"],"attrs":{"研究边界":"新边界"}}
        draft = preview_file([rename])
        assert draft["rows"][0]["operation"] == "更新"
        send("publish-import",version=2,token=draft["token"],digest=draft["digest"],lines=[2]).raise_for_status()
        current = client.get(url).json()
        assert any(row["name"] == "保留" for row in current["nodes"])
        saved = next(row for row in current["nodes"] if row["id"] == topic["id"])
        assert saved["name"] == "新名" and saved["attrs"] == {"定义":"库定义","研究边界":"新边界"}
        fresh = client.get(url+"/export").json()["rows"]
        assert next(row for row in fresh if row["path"] == ["甲","新名"])["exchange"]["id"] == number
        assert all(row["error"] for row in preview_file([rename,rename])["rows"])
        child = next(row for row in fresh if row["path"] == ["甲","新名"])
        target = next(row for row in fresh if row["path"] == ["乙"])
        moving = child | {"path":["乙","新名"],"exchange":child["exchange"] | {"parent":target["exchange"]["id"]}}
        draft = preview_file([moving])
        assert draft["rows"][0]["operation"] == "移动"
        send("publish-import",version=3,token=draft["token"],digest=draft["digest"],lines=[2]).raise_for_status()
        fresh = client.get(url+"/export").json()["rows"]
        assert next(row for row in fresh if row["path"] == ["乙","新名"])["exchange"]["id"] == number
        insert_papers(root,1)
        send("assign",version=4,paper=1,rev=0,links=[{"topic":topic["id"],"role":"core"}]).raise_for_status()
        child = next(row for row in fresh if row["path"] == ["乙","新名"])
        other = next(row for row in fresh if row["path"] == ["甲"])
        blocked = child | {"path":["甲","新名"],"exchange":child["exchange"] | {"parent":other["exchange"]["id"]}}
        assert "历史引用" in preview_file([blocked])["rows"][0]["error"]
        with db.connect(root) as c:
            c.execute("BEGIN IMMEDIATE")
            tree=research.nodes(c)
            research.publish(c,tree,{"changes":[tree[topic["id"]] | {"active":0}]})
        disabled = next(row for row in client.get(url+"/export").json()["rows"] if row["path"] == ["乙","新名"])
        disabled.pop("active")
        draft = client.post(url+"/preview?fmt=json&tracked=true",files={
            "file":("optional.json",json.dumps({"schema":1,"rows":[disabled]}).encode())}).json()
        assert draft["rows"][0]["operation"] == "复用"
        send("publish-import",version=5,token=draft["token"],digest=draft["digest"],lines=[1]).raise_for_status()
        assert not next(n for n in client.get(url).json()["nodes"] if n["id"] == topic["id"])["active"]

    second = tmp_path/"second"
    with TestClient(create_app(Settings(second,doi_enabled=False))) as client:
        session = client.get(url).json()["session"]
        for base in (0,1):
            draft = preview_file(fresh)
            assert not any(row["error"] for row in draft["rows"])
            send("publish-import",version=base,token=draft["token"],digest=draft["digest"],
                 lines=[row["line"] for row in draft["rows"]]).raise_for_status()
        assert client.get(url).json()["version"] == 1
        assert topic["id"] not in {row["id"] for row in client.get(url).json()["nodes"]}
        with db.connect(second) as c:
            assert c.execute("SELECT count(*) FROM research_exchange_nodes").fetchone()[0] == len(fresh)
            assert not c.execute("SELECT * FROM research_links").fetchall()
            assert not c.execute("SELECT * FROM research_calls").fetchall()


def test_rc2_legacy_inheritance_mapping_and_undo(tmp_path, monkeypatch):
    root,_ = old(tmp_path,monkeypatch)
    insert_papers(root,3)
    with db.connect(root) as c:
        c.execute("INSERT INTO categories(id,name,normalized_name,active) VALUES(1,'甲','甲',1),(2,'乙','乙',0)")
        c.execute("UPDATE papers SET category_id=1 WHERE id<3")
        c.execute("UPDATE papers SET category_id=2 WHERE id=3")
    with TestClient(create_app(Settings(root,doi_enabled=False))) as client:
        url = "/api/v1/research"
        session = client.get(url).json()["session"]
        def send(action, **values):
            return client.post(url,json={"action":action,"session":session,**values})
        send("publish",version=0,rows=[{"path":["领域"]}]).raise_for_status()
        domain = client.get(url).json()["nodes"][0]["id"]
        scope = {"domain":domain,"categories":[1,2],"version":1}
        draft = send("inherit-preview",**scope).json()
        send("inherit",**scope,digest=draft["digest"]).raise_for_status()
        topics = {n["name"]:n for n in client.get(url).json()["nodes"]}
        assert not topics["乙"]["active"]
        with db.connect(root) as c:
            assert not c.execute("SELECT * FROM research_links").fetchall()
        records = [row for row in client.get(url+"/legacy").json() if row["category_id"] == 1]
        mapping = {"category":1,"topic":topics["甲"]["id"],"version":2,"papers":records,"token":"map-1"}
        result = send("map",**mapping).json()
        assert send("map",**mapping).json() == result
        assert send("map",**(mapping|{"papers":records[:1]})).status_code == 409
        send("assign",version=2,paper=2,rev=1,links=[]).raise_for_status()
        response = send("review",version=2,decision="undo",batch=result["batch"]).json()
        assert response["applied"] == [1] and response["skipped"][0]["paper"] == 2
        with db.connect(root) as c:
            assert research.state(c,1)["mode"] == "legacy"
            assert research.state(c,2)["mode"] == "cleared"
            assert research.state(c,3)["mode"] == "legacy"
            assert [row[0] for row in c.execute("SELECT category_id FROM papers ORDER BY id")] == [1,1,2]
            assert not c.execute("SELECT * FROM research_calls").fetchall()


def test_rc2_019_fault_keeps_018(tmp_path, monkeypatch):
    root, migrations = old(tmp_path,monkeypatch,18)
    real = next((ROOT/"migrations").glob("019*")).read_text(encoding="utf8")
    broken = migrations/"019_fault.sql"
    broken.write_text(real+"\nINVALID_MIGRATION;",encoding="utf8")
    with monkeypatch.context() as patch:
        patch.setattr(db,"ROOT",migrations.parent)
        with pytest.raises(sqlite3.OperationalError):
            db.initialize(root)
        with db.connect(root) as c:
            assert c.execute("PRAGMA user_version").fetchone()[0] == 18
            assert not c.execute("SELECT 1 FROM sqlite_master WHERE name='research_exchange_nodes'").fetchone()
    db.initialize(root)
    with db.connect(root) as c:
        assert c.execute("PRAGMA user_version").fetchone()[0] == 31


def test_move_and_conflict(tmp_path):
    db.initialize(tmp_path)
    insert_papers(tmp_path,1)
    with db.connect(tmp_path) as c:
        research.publish(c,{},{"rows":[{"path":[d,"A","B","恢复"]} for d in ["甲","乙"]]+[{"path":["丙"]}]})
        tree=research.nodes(c)
        first,second=[n for n in tree if tree[n]["level"]==2]
        dest=next(n for n in tree if tree[n]["name"]=="丙")
        src=tree[first]["parent"]
        target=dest if dest!=tree[src]["parent"] else None
        preview=research.impact(c,tree,src)
        research.assign(c,tree,1,1,dict(rev=0,links=[dict(topic=first,role="core")]))
        with pytest.raises(RequestError):
            research.restructure(c,tree,dict(id=src,operation="move",target=target,impact=preview))
        with pytest.raises(RequestError,match="同名"):
            research.restructure(c,tree,dict(id=first,operation="merge",target=second,impact=research.impact(c,tree,first)))
        before=research.state(c,1)
        research.restructure(c,tree,dict(id=src,operation="move",target=target,impact=research.impact(c,tree,src)))
        after=research.state(c,1)
        assert after["links"][0]["inactive"] and before["links"][0]["path"]==after["links"][0]["path"]
        assert not c.execute("PRAGMA foreign_key_check").fetchall()


def test_space_and_backup(tmp_path,monkeypatch):
    root,_=old(tmp_path,monkeypatch)
    from types import SimpleNamespace
    with monkeypatch.context() as p:
        p.setattr(shutil,"disk_usage",lambda path:SimpleNamespace(free=1))
        with pytest.raises(RuntimeError,match="空间"):
            db.initialize(root)
    db.initialize(root)
    insert_papers(root,1)
    with db.connect(root) as c:
        c.execute("UPDATE research_state SET outbound=3")
    archive=tmp_path/"backup.zip"
    desktop_backup.create(root,archive)
    checksum=desktop_backup.sidecar(archive)
    saved=checksum.read_bytes()
    checksum.write_text("0"*64)
    with pytest.raises(ValueError):
        desktop_backup.restore(archive,tmp_path,"bad")
    checksum.write_bytes(saved)
    desktop_backup.restore(archive,tmp_path,"restored")
    with db.connect(tmp_path/"restored") as c:
        assert c.execute("SELECT outbound FROM research_state").fetchone()[0]==0
    with db.connect(root) as c:
        assert c.execute("SELECT outbound FROM research_state").fetchone()[0]==3


def test_local_query(tmp_path):
    db.initialize(tmp_path)
    with db.connect(tmp_path) as c:
        research.publish(c,{},{"rows":[dict(path=["甲","公共采购网络"])]})
    q=research.local_filter(tmp_path,"近十年使用博弈论方法研究公共采购网络的理论论文")["research"]
    assert q["to"]-q["from"]==9 and q["facets"]==dict(method=["博弈论"],paper_type=["理论论文"])
    assert len(q["topics"])==1
    with db.connect(tmp_path) as c:
        research.publish(c,research.nodes(c),{"rows":[dict(path=["乙","公共采购网络"])]})
    with pytest.raises(RequestError):
        research.local_filter(tmp_path,"研究公共采购网络")


def test_partial_legacy_map(tmp_path,monkeypatch):
    root,_=old(tmp_path,monkeypatch)
    insert_papers(root,2)
    with db.connect(root) as c:
        c.execute("INSERT INTO categories VALUES(1,'旧值','旧值',0,CURRENT_TIMESTAMP)")
        c.execute("UPDATE papers SET category_id=1")
    with TestClient(create_app(Settings(root,doi_enabled=False))) as client:
        url="/api/v1/research"
        session=client.get(url).json()["session"]
        assert client.post(url,json=dict(session=session,action="publish",version=0,rows=[dict(path=["领域","新值"])] )).status_code==200
        topic=client.get(url).json()["nodes"][1]["id"]
        items=client.get(url+"/legacy").json()
        assert len(items)==2 and not items[0]["active"]
        cmd=dict(session=session,action="map",version=1,topic=topic,category=1,papers=[items[0]])
        assert client.post(url,json=cmd).status_code==200
        assert client.post(url,json=cmd).status_code==409
        assert client.get(url+"/legacy").json()==[items[1]]
        with db.connect(root) as c:
            assert research.state(c,1)["links"][0]["topic"]==topic
            assert c.execute("SELECT count(*) FROM papers WHERE category_id=1").fetchone()[0]==2


def test_legacy_backup_resume_retry(tmp_path,monkeypatch):
    import httpx
    from app.desktop_server import Runtime
    root,_=old(tmp_path,monkeypatch)
    insert_papers(root,4)
    with db.connect(root) as c:
        c.execute("INSERT INTO import_batches VALUES(1,NULL,'fixture',4,'2026-01-01T00:00:00Z')")
        for i,status in enumerate(["queued","waiting_retry","running","succeeded"],1):
            c.execute("""INSERT INTO import_files(id,batch_id,ordinal,original_name,byte_size,state,stage,paper_id)
                    VALUES(?,1,?,'fixture',1,'imported','done',?)""",(i,i,i))
            add_job(c,"organize_paper",status,file=i,paper=i)
            add_job(c,"reading_notes","succeeded",file=i,paper=i)
            add_job(c,"abstract_translate","skipped",file=i,paper=i)
    calls=[]
    def reject(req):
        calls.append(1)
        return httpx.Response(500)
    settings=Settings(root,model_api_key="fixture",model_name="mock",model_base_url="https://example.invalid")
    from types import SimpleNamespace
    for _ in range(2):
        app=create_app(settings,httpx.MockTransport(reject),httpx.MockTransport(reject),desktop=True)
        with TestClient(app) as client:
            runtime=Runtime(SimpleNamespace(settings=lambda _:settings))
            runtime.root=root
            runtime.app=app
            runtime.resume([1,4,7,10])
            assert client.post("/api/v1/jobs/1/retry",json={"mode":"failed"}).status_code==409
            assert client.post("/api/v1/papers/1/initial-review").status_code==202
            with db.connect(root) as c:
                assert c.execute("SELECT count(*) FROM jobs").fetchone()[0]==12
                assert not c.execute("SELECT 1 FROM research_links").fetchone()
        assert calls==[]
    desktop_backup.create(root,tmp_path/"old.zip")
    desktop_backup.restore(tmp_path/"old.zip",tmp_path,"copy")
    with db.connect(tmp_path/"copy") as c:
        assert c.execute("SELECT count(*) FROM legacy_job_holds").fetchone()[0]==3


def test_visual_library_filter(tmp_path):
    db.initialize(tmp_path)
    insert_papers(tmp_path, 5)
    with db.connect(tmp_path) as c:
        for i, label in enumerate(["逐页初稿", "离线修复初稿", "实测终稿", "缺页草稿", "上次工作版本"], 1):
            version = str(i) * 32
            c.execute("INSERT INTO visual_versions(version,paper,label) VALUES(?,?,?)", (version, i, label))
            if i != 4:
                path = tmp_path / "tex-artifacts" / str(i) / version / "translation.pdf"
                path.parent.mkdir(parents=True)
                path.write_bytes(b"%PDF")
        c.execute("INSERT INTO visual_versions(version,paper,label) VALUES(?,1,'上次工作版本')", ("a"*32,))
    def ids(state):
        return {r["id"] for r in library.list_papers(tmp_path, workspace=True, tex_state=state)["items"]}
    assert ids("available") == {1, 2, 3}
    assert ids("unavailable") == {4, 5}
    assert {r["id"] for r in library.list_papers(tmp_path)["items"] if r["has_translation"]} == {1, 2, 3}


def test_combined_filters(tmp_path):
    db.initialize(tmp_path)
    insert_papers(tmp_path,3)
    with db.connect(tmp_path) as c:
        research.publish(c,{},{"rows":[{"path":[d,"网络","风险","恢复"]} for d in ["甲","乙"]]})
        tree=research.nodes(c)
        topics=[k for k,n in tree.items() if n["level"]==2]
        domains=[k for k,n in tree.items() if n["level"]==0]
        direct_parent=tree[topics[0]]["parent"]
        c.execute("INSERT INTO collections(id,name,normalized_name) VALUES(1,'A','a')")
        c.execute("INSERT INTO collections(id,name,normalized_name,parent_id) VALUES(2,'B','b',1),(3,'C','c',1)")
        c.execute("INSERT INTO collection_papers VALUES(2,1),(3,1),(2,2),(2,3)")
        for i in range(1,4):
            assignments=topics+[direct_parent] if i==1 else topics
            research.assign(c,tree,1,i,dict(rev=0,links=[dict(topic=t,role="related") for t in assignments],facets={"method":["博弈论"]}))
            organization.replace_tags(c,i,["甲","乙"] if i!=2 else ["甲"],"user")
        c.execute("UPDATE papers SET year=2025")
        c.execute("""INSERT INTO tex_tasks(paper_id,source_sha256,plan_json,published_version)
                    SELECT id,sha256,'{"items":[]}',? FROM papers WHERE id<>3""",("a"*32,))
    query=json.dumps({"topics":domains,"facets":{"method":["博弈论"]},"from":2020,"to":2025})
    result=library.list_papers(tmp_path,workspace=True,collection_id=1,research_filter=query,
                               tag_ids=[1,2],tex_state="available",limit=1)
    assert result["total"]==1 and result["items"][0]["id"]==1
    assert all(result["topic_counts"][key]==1 for key in domains)
    assert result["topic_counts"][direct_parent]==1


def test_portable_roundtrip(tmp_path):
    url="/api/v1/research"
    for name in ("first","second"):
        root=tmp_path/name
        with TestClient(create_app(Settings(root,doi_enabled=False))) as client:
            insert_papers(root,1)
            view=client.get(url).json()
            if name=="first":
                rows=[dict(path=["甲"],attrs={"偏好":"PRIVATE"}),dict(path=["甲","网络","韧性","恢复"]),dict(path=["乙","网络","韧性","恢复"])]
            else:
                assert client.post(url,json=old_cmd).status_code==409
                rows=client.post(url+"/preview?fmt=json",files={"file":("x.json",raw)}).json()
            cmd=dict(session=view["session"],action="publish",version=0,rows=rows)
            assert client.post(url,json=cmd).status_code==200
            tree=client.get(url).json()["nodes"]
            ids={n["id"] for n in tree}
            if name=="first":
                old_ids=ids
                old_cmd=dict(cmd,action="assign",paper=1,rev=0,version=1,links=[dict(topic=next(n["id"] for n in tree if n["level"]==1),role="core")])
                assert client.post(url,json=old_cmd).status_code==200
                raw=client.get(url+"/export").content
                assert b"PRIVATE" not in raw and not any(key.encode() in raw for key in ids)
                csv=client.get(url+"/export?fmt=csv").json()
                assert len(preview(csv.encode(),"csv"))==len(ids)
            else:
                assert not ids.intersection(old_ids) and len(ids)==len(old_ids)
                assert client.get("/api/v1/papers/1").json()["research"]["links"]==[]
                assert client.post(url,json=dict(cmd,version=1)).status_code==200
                assert client.get(url).json()["version"]==1
                assert client.get(url).json()["counts"]=={}


def test_inert_import_conflicts(tmp_path):
    buf=io.BytesIO()
    with zipfile.ZipFile(buf,"w") as z:
        z.writestr("_rels/.rels",'<Relationship TargetMode="External" Target="https://example.invalid/"/>')
    with pytest.raises(ValueError):
        preview(buf.getvalue(),"xlsx")
    data=preview("甲,主题\n甲,主题\n甲,,缺级\n甲,=1+1".encode(),"csv")
    assert data[1]["duplicate"] and data[2]["error"] and data[3]["error"]
    db.initialize(tmp_path)
    with db.connect(tmp_path) as c:
        research.publish(c,{},{"rows":data[:2]})
        assert len(research.nodes(c))==2
        with pytest.raises(RequestError):
            research.publish(c,research.nodes(c),{"rows":data[2:]})
        assert len(research.nodes(c))==2

