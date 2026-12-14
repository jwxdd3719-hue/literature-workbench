import sqlite3

import pytest
from fastapi.testclient import TestClient

from app import db, research
from app.config import Settings
from app.main import create_app
from app.research_import import write_workbook

URL = "/api/v1/research"


def command(client, action, **values):
    view = client.get(URL).json()
    return client.post(URL, json={"action": action, "session": view["session"],
                                 "version": view["version"], **values})


def seed_legacy(connection, count, *, first=1):
    connection.execute("INSERT OR IGNORE INTO categories(id,name,normalized_name) VALUES(1,'旧分类','旧分类')")
    connection.executemany("""INSERT INTO papers(id,original_name,pdf_relpath,sha256,byte_size,page_count,title,
        authors_json,author_keywords_json,field_states_json,parser_version,parse_state,storage_state,category_id,category_source)
        VALUES(?,?,?,printf('%064x',?),100,1,?,'[]','[]','{}','fixture','ready','ready',1,'ai')""",
        [(pid, f"{pid}.pdf", f"pdfs/{pid}.pdf", pid, f"合成旧论文 {pid}") for pid in range(first,first+count)])
    connection.execute("""UPDATE research_state SET mode='legacy',
        original=json_array(1,'ai',0,0,0) WHERE paper BETWEEN ? AND ?""", (first,first+count-1))


def run_job(client, action, job):
    response = command(client, action, id=job["id"], cursor=job["cursor"])
    response.raise_for_status()
    return response.json()


def test_segmented_mapping_restart_retry_and_reversal(tmp_path):
    settings = Settings(tmp_path, doi_enabled=False)
    with TestClient(create_app(settings)) as client:
        command(client, "publish", rows=[{"path":["领域","映射目标"]}]).raise_for_status()
        with db.connect(tmp_path) as c:
            seed_legacy(c, 1004)
            c.execute("""CREATE TRIGGER fixture_fail BEFORE INSERT ON research_links WHEN new.paper=502
                 BEGIN SELECT raise(ABORT,'synthetic failure'); END""")
        topic = next(n["id"] for n in client.get(URL).json()["nodes"] if n["level"]==1)
        rows = [{"id":pid,"rev":0} for pid in range(1,1003)]
        cmd = {"papers":rows,"category":1,"topic":topic,"token":"same-frozen-list"}
        response = command(client, "map-start", **cmd)
        response.raise_for_status()
        job = response.json()
        assert job["counts"] == {"pending":1002}
        first = run_job(client,"map-step",job)
        assert first["counts"] == {"applied":500,"pending":502}
        assert run_job(client,"map-step",job) == first
        assert command(client,"map-start",**cmd).json() == first
        assert command(client,"map-start",**(cmd|{"papers":rows[:-1]})).status_code == 409
        command(client,"assign",paper=501,rev=0,links=[]).raise_for_status()

    with TestClient(create_app(settings)) as client:
        assert client.get(URL+"/mapping-batches").json()[0] == first
        second = run_job(client,"map-step",first)
        assert second["counts"] == {"applied":998,"conflict":1,"failed":1,"pending":2}
        third = run_job(client,"map-step",second)
        assert third["counts"] == {"applied":1000,"conflict":1,"failed":1}
        with db.connect(tmp_path) as c:
            c.execute("DROP TRIGGER fixture_fail")
        job = run_job(client,"map-retry",third)
        assert job["counts"] == {"applied":1001,"conflict":1}
        command(client,"assign",paper=1,rev=1,links=[]).raise_for_status()
        assert command(client,"review",decision="undo",batch=job["batch"]).status_code == 409
        job = run_job(client,"map-undo",job)
        assert job["phase"] == "undo"
        job = run_job(client,"map-step",job)
        assert job["counts"] == {"kept":1,"reversed":499,"conflict":1,"applied":501}

    with TestClient(create_app(settings)) as client:
        job = run_job(client,"map-step",job)
        job = run_job(client,"map-step",job)
        assert job["phase"] == "undone" and job["counts"] == {"kept":1,"conflict":1,"reversed":1000}
        assert run_job(client,"map-step",job) == job
    with db.connect(tmp_path) as c:
        assert c.execute("SELECT count(*) FROM research_links").fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM research_decisions WHERE batch=? AND reversed=1",
                         (job["batch"],)).fetchone()[0] == 1000
        assert c.execute("SELECT count(*) FROM research_state WHERE mode='cleared'").fetchone()[0] == 2
        assert c.execute("SELECT rev FROM research_state WHERE paper=1004").fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM papers WHERE category_id=1 AND category_source='ai'").fetchone()[0] == 1004
        assert c.execute("SELECT count(*) FROM research_calls").fetchone()[0] == 0
        assert not c.execute("PRAGMA foreign_key_check").fetchall()


def test_020_rollback_and_restored_mapping_guard(tmp_path, monkeypatch):
    from test_research_core import old
    root, migrations = old(tmp_path, monkeypatch, 19)
    migration = next((db.ROOT/"migrations").glob("020*"))
    (migrations/migration.name).write_text(migration.read_text(encoding="utf8")+"\nINVALID_MIGRATION;",encoding="utf8")
    with monkeypatch.context() as patch:
        patch.setattr(db,"ROOT",migrations.parent)
        with pytest.raises(sqlite3.OperationalError):
            db.initialize(root)
        with db.connect(root) as c:
            assert c.execute("PRAGMA user_version").fetchone()[0] == 19
            assert not c.execute("SELECT 1 FROM sqlite_master WHERE name='research_mapping_batches'").fetchone()
    db.initialize(root)
    db.initialize(root)
    with TestClient(create_app(Settings(root,doi_enabled=False))) as client:
        command(client,"publish",rows=[{"path":["领域","目标"]}]).raise_for_status()
        with db.connect(root) as c:
            assert c.execute("PRAGMA user_version").fetchone()[0] == 31
            seed_legacy(c,1)
        topic=next(n["id"] for n in client.get(URL).json()["nodes"] if n["level"]==1)
        job=command(client,"map-start",papers=[{"id":1,"rev":0}],category=1,topic=topic,token="a").json()
        assert job["counts"] == {"pending":1}
    copied=tmp_path/"restored"
    copied.mkdir()
    with db.connect(root) as original, db.connect(copied) as restored:
        original.backup(restored)
    with TestClient(create_app(Settings(copied,doi_enabled=False))) as client:
        assert client.get(URL+"/mapping-batches").json()==[]
        assert command(client,"map-step",id=job["id"],cursor=0).status_code==409
        assert command(client,"map-undo",id=job["id"],cursor=0).status_code==409
    with db.connect(root) as c:
        assert not c.execute("SELECT 1 FROM research_links").fetchone()
        assert c.execute("SELECT outcome FROM research_mapping_items").fetchone()[0] == "pending"


def test_xlsx_omission_and_referenced_move_show_separate_preview(tmp_path):
    with TestClient(create_app(Settings(tmp_path,doi_enabled=False))) as client:
        command(client,"publish",rows=[
            {"path":["甲","主题","子项","细词"]},{"path":["乙","主题"]},{"path":["丙"]}]).raise_for_status()
        with db.connect(tmp_path) as c:
            seed_legacy(c,2)
        tree = client.get(URL).json()["nodes"]
        topic = next(n for n in tree if n["name"]=="子项")
        word = next(n for n in tree if n["name"]=="细词")
        command(client,"assign",paper=1,rev=0,links=[
            {"topic":topic["id"],"role":"core","terms":[word["id"]]}]).raise_for_status()
        with db.connect(tmp_path) as c:
            c.execute("INSERT INTO research_exclusions VALUES(2,?)",(word["id"],))
        rows = client.get(URL+"/export").json()["rows"]
        source = next(row for row in rows if row["path"]==["甲","主题"])
        other = next(row for row in rows if row["path"]==["丙"])
        scope = (source["exchange"]["source"],source["exchange"]["base"])
        moved = source | {"path":["丙","主题"],"exchange":source["exchange"]|{"parent":other["exchange"]["id"]}}
        def preview(items):
            reply=client.post(URL+"/preview?fmt=xlsx&tracked=true",files={
                "file":("fixture.xlsx",write_workbook(items,scope=scope))})
            reply.raise_for_status()
            return reply.json()
        empty = preview([])
        assert len(empty["omitted"]) == len(rows) and not empty["rows"]
        result = preview([moved])
        assert len(result["omitted"]) == len(rows)-1
        refs = result["rows"][0]["move_conflict"]
        assert refs["papers"] == 2
        assert {k:refs["references"][k] for k in ("links","terms","exclusions")} == {"links":1,"terms":1,"exclusions":1}
        assert command(client,"publish-import",token=result["token"],digest=result["digest"],lines=[2]).status_code==409
        destination = next(n["id"] for n in tree if n["name"]=="乙")
        move = {"id":refs["node"],"target":destination,"operation":"move"}
        structural = command(client,"impact",**move).json()
        assert structural["conflicts"] == ["主题"] and len(structural["papers"]) == 2
        assert command(client,"restructure",impact=structural,**move).status_code == 409
        result = preview([other])
        command(client,"publish-import",token=result["token"],digest=result["digest"],lines=[2]).raise_for_status()
        assert client.get(URL).json()["version"]==1
        with db.connect(tmp_path) as c:
            assert research.state(c,1)["links"][0]["terms"] == [word["id"]]
            assert research.state(c,2)["excluded"] == [word["id"]]
