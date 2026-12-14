import hashlib
import shutil
import sqlite3

import httpx
import pytest
from fastapi.testclient import TestClient

from app import chinese_pdfs, db, desktop_backup
from app.config import ROOT, Settings
from app.main import API, create_app


def insert_papers(root, count):
    with db.connect(root) as connection:
        for ident in range(1, count + 1):
            relative = f"pdfs/{ident}.pdf"
            original = f"source attachment {ident}\n".encode()
            (root / relative).write_bytes(original)
            connection.execute(
                """INSERT INTO papers(id,original_name,pdf_relpath,sha256,byte_size,page_count,title,title_zh,
                       authors_json,author_keywords_json,field_states_json,parser_version,parse_state,storage_state)
                   VALUES(?,?,?,?,?,1,?,?,'["Ada Example"]','[]','{}','fixture','ready','ready')""",
                (ident, f"{ident}.pdf", relative, hashlib.sha256(original).hexdigest(), len(original),
                 f"Paper {ident:03}", f"论文 {ident:03}"),
            )


def folder(client, name, parent=None):
    response = client.post(f"{API}/collections", json={"name": name, "parent_id": parent})
    assert response.status_code == 201, response.text
    return response.json()["id"]


def edit_memberships(client, ident, operation, ids):
    return client.patch(f"{API}/collections/{ident}/memberships", json={"operation": operation, "paper_ids": ids})


def papers(client, **params):
    response = client.get(f"{API}/papers", params=params | {"workspace": True})
    assert response.status_code == 200, response.text
    return response.json()


def test_collection_filter_and_batch_consistency(tmp_path):
    async def no_model(_):
        pytest.fail("Reading or organizing the library must not invoke the model.")

    app = create_app(Settings(data_dir=tmp_path, model_base_url="https://model.example/v1",
                             model_name="mock", model_api_key="mock"),
                     model_transport=httpx.MockTransport(no_model))
    with TestClient(app) as client:
        insert_papers(tmp_path, 72)
        parent = folder(client, "阅读清单")
        child = folder(client, "深读", parent)
        second = folder(client, "速读", parent)
        outside = folder(client, "其他")
        assert client.post(f"{API}/collections", json={"name": " 阅读清单　"}).status_code == 409
        assert client.patch(f"{API}/collections/{parent}", json={"parent_id": child}).status_code == 409
        assert client.patch(f"{API}/collections/{child}", json={"parent_id": child}).status_code == 409
        assert edit_memberships(client, child, "add", [1, 999]).status_code == 404
        assert papers(client, collection_id=child)["total"] == 0
        assert edit_memberships(client, child, "add", [1, 1, 2]).json() == {"changed": 2, "already_satisfied": 0}
        assert edit_memberships(client, second, "add", [1, 3]).status_code == 200
        assert edit_memberships(client, parent, "add", [1]).status_code == 200
        assert edit_memberships(client, outside, "add", [1]).status_code == 200
        assert edit_memberships(client, child, "add", [1]).json() == {"changed": 0, "already_satisfied": 1}
        assert papers(client, collection_id=parent)["total"] == 3
        assert papers(client, limit=50, offset=0, sort="title", anchor_id=60)["offset"] == 50

        assert client.post(f"{API}/categories", json={"name": "语言学"}).status_code == 409
        with db.connect(tmp_path) as con:
            cat = con.execute("INSERT INTO categories(name,normalized_name) VALUES('语言学','语言学')").lastrowid
            con.execute("UPDATE papers SET category_id=? WHERE id IN (1,2)",(cat,))
            con.execute("UPDATE research_state SET mode='legacy' WHERE paper IN (1,2)")
        for ident, tags in ((1, ["聚类", "数学"]), (2, ["聚类"])):
            response = client.patch(f"{API}/papers/{ident}/organization",
                                    json={"expected_version": 0, "tags": tags})
            assert response.status_code == 200, response.text
        tags = [item["id"] for item in client.get(f"{API}/tags").json()["items"]]
        for query in ("论文", "PAPER", "aDa"):
            result = papers(client, collection_id=parent, q=query, category_id=cat, tag_id=tags,
                            translation_state="not_started", sort="title", limit=1)
            assert result["total"] == 1
            assert result["items"][0]["id"] == 1
        assert client.patch(f"{API}/papers/1/organization",
                            json={"expected_version": 0, "tags": []}).status_code == 409
        assert client.post(f"{API}/collection-membership-options", json={"paper_ids": [1, 2]}).json()["items"]
        assert edit_memberships(client, child, "remove", [1, 2]).json() == {"changed": 2, "already_satisfied": 0}
        assert papers(client, collection_id=parent)["total"] == 2
        assert client.patch(f"{API}/collections/{second}", json={"parent_id": None}).status_code == 200
        assert papers(client, collection_id=parent)["total"] == 1
        assert edit_memberships(client, child, "add", [1]).status_code == 200

        url = f"{API}/collections/{parent}"
        impact = client.get(url + "/delete-preview").json()
        assert (len(impact["items"]), impact["memberships"], impact["papers"]) == (2, 2, 1)
        assert edit_memberships(client, child, "add", [4]).status_code == 200
        assert client.delete(url, params={"confirmation": impact["confirmation"]}).status_code == 409
        impact = client.get(url + "/delete-preview").json()
        assert client.delete(url, params={"confirmation": impact["confirmation"]}).status_code == 200
        assert papers(client)["total"] == 72
        assert papers(client, collection_id=outside)["total"] == 1
        detail = client.get(f"{API}/papers/1/workspace-detail").json()
        assert {collection["id"] for collection in detail["collections"]} == {outside, second}
        assert detail["organization_version"] == 1
        assert client.get(f"{API}/papers/1/pdf").content == b"source attachment 1\n"


def seed_translation(root):
    with db.connect(root) as connection:
        section = connection.execute(
            """INSERT INTO sections(paper_id,ordinal,title,page_from,page_to,parse_state,issue_codes_json)
               VALUES(1,1,'Results',1,1,'ready','[]') RETURNING id""",
        ).fetchone()[0]
        connection.execute(
            """INSERT INTO source_units(id,paper_id,section_id,kind,ordinal,original_text,page_from,page_to,parse_state,
                                         issue_codes_json,locations_json,protected_spans_json)
               VALUES(1,1,?,'body',1,'Result',1,1,'ready','[]','[]','[]'),
                     (2,1,NULL,'abstract',1,'Abstract',1,1,'ready','[]','[]','[]')""", (section,),
        )
        connection.execute("INSERT INTO translations(unit_id,text_zh,state) VALUES(1,'正文译文','ready'),(2,'中文摘要','ready')")
        connection.execute("INSERT INTO translation_revisions(unit_id,text_zh,source) VALUES(1,'人工校订','manual')")
        connection.execute("INSERT INTO chinese_pdfs(paper_id,layout_json) VALUES(1,'{\"preserve\":[],\"placements\":[]}')")


def test_translation_filter_uses_saved_work_and_keeps_archived_artifact(tmp_path):
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        insert_papers(tmp_path, 2)
        seed_translation(tmp_path)
        url = f"{API}/papers/1/workspace-detail"
        detail = client.get(url).json()
        assert detail["abstract_translation"]["text_zh"] == "中文摘要"
        assert detail["translation"]["state"] == "ready"
        with db.connect(tmp_path) as connection:
            task_id = connection.execute("""INSERT INTO agent_tasks(paper_id,role,include_body,state,stage)
                                            VALUES(1,'translation',1,'running','pdf') RETURNING id""").fetchone()[0]
        state = client.get(url).json()["translation"]
        assert (state["state"], state["stage"], state["task_id"]) == ("processing", "body", task_id)
        with db.connect(tmp_path) as connection:
            connection.execute("UPDATE agent_tasks SET state='failed',error_code='CHINESE_PDF_FAILED' WHERE id=?", (task_id,))
        assert papers(client, translation_state="ready")["total"] == 1
        assert not client.get(API + "/agent-tasks").json()["items"]
        key = "1" * 24
        path = chinese_pdfs.artifact(tmp_path, 1, key)
        path.parent.mkdir()
        with db.connect(tmp_path) as connection:
            connection.execute("UPDATE agent_tasks SET state='succeeded',error_code=NULL WHERE id=?", (task_id,))
            connection.execute("UPDATE chinese_pdfs SET artifact_key=?", (key,))
        path.write_bytes(b"saved generated artifact")
        assert papers(client, translation_state="ready")["total"] == 1
        assert client.get(f"{API}/papers/1/chinese-pdf?download=true").status_code == 404
        assert path.read_bytes() == b"saved generated artifact"
        with db.connect(tmp_path) as connection:
            connection.execute("""INSERT INTO source_units(id,paper_id,section_id,kind,ordinal,original_text,page_from,page_to,
                                              parse_state,issue_codes_json,locations_json,protected_spans_json)
                                  VALUES(3,1,1,'body',2,'',1,1,'needs_review','[]','[]','[]')""")
        assert papers(client, translation_state="needs_resume")["total"] == 1
        assert client.get(url).json()["translation"]["source_gaps"] == [1]


def test_desktop_full_text_uses_tex_status_and_retires_legacy_work(tmp_path):
    settings = Settings(data_dir=tmp_path, doi_enabled=False)
    db.initialize(tmp_path)
    insert_papers(tmp_path, 2)
    seed_translation(tmp_path)
    with db.connect(tmp_path) as connection:
        connection.execute("""INSERT INTO tex_tasks(paper_id,source_sha256,plan_json,state)
                              VALUES(2,'fixture','{}','published')""")
        legacy_task = connection.execute("""INSERT INTO agent_tasks(paper_id,role,include_body,state)
                                             VALUES(1,'translation',1,'queued') RETURNING id""").fetchone()["id"]
    with TestClient(create_app(settings, desktop=True)) as client:
        assert papers(client, tex_state="published")["items"][0]["id"] == 2
        assert papers(client, tex_state="not_started")["items"][0]["id"] == 1
        base = API + "/papers/1"
        assert client.get(base + "/workspace-detail").json()["tex_state"] == "not_started"
        assert client.get("/papers/1?classic=true").text.count("生成 TeX 版") == 1
        assert 'id="body-content"' not in client.get("/papers/1?classic=true").text
        assert client.post(base + "/translation-jobs", json={"scope": "full"}).status_code == 410
        selection = {"paper_ids": [1], "retrieval": False, "translation": True, "include_body": True}
        assert client.post(API + "/agent-tasks", json=selection).status_code == 410
        assert client.get(API + "/agent-tasks").json()["items"] == []
        assert client.get(base + "/body-document/markdown").status_code == 410
        assert client.get("/papers/1/body-fragment").status_code == 410
        assert client.post(API + "/exports", json={"paper_ids": [1], "translations": [
            {"paper_id": 1, "scope": "full"}]}).status_code == 410
        body = client.get(base + "/body-document").json()["items"]
        assert body[0]["translation"]["text_zh"] == "人工校订"
    with db.connect(tmp_path) as connection:
        assert connection.execute("SELECT control FROM agent_tasks WHERE id=?", (legacy_task,)).fetchone()[0] == "cancelled"


def test_migration_is_additive_atomic_and_backed_up(tmp_path, monkeypatch):
    migrations = tmp_path / "schema" / "migrations"
    migrations.mkdir(parents=True)
    for migration in (ROOT / "migrations").glob("00*.sql"):
        shutil.copyfile(migration, migrations / migration.name)
    root = tmp_path / "old-library"
    monkeypatch.setattr(db, "ROOT", migrations.parent)
    db.initialize(root)
    insert_papers(root, 1)
    seed_translation(root)
    sql = (ROOT / "migrations/010_collections.sql").read_text(encoding="utf-8")
    target = migrations / "010_collections.sql"
    target.write_text(sql + "\nINVALID SQL;", encoding="utf-8")
    with pytest.raises(sqlite3.OperationalError):
        db.initialize(root)
    with db.connect(root) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 9
        assert not connection.execute("SELECT 1 FROM sqlite_master WHERE name='collections'").fetchone()
    target.write_text(sql, encoding="utf-8")
    db.initialize(root)
    db.initialize(root)
    with db.connect(root) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 10
        assert connection.execute("SELECT count(*) FROM collections").fetchone()[0] == 0
        connection.execute("INSERT INTO collections(name,normalized_name) VALUES('验证','验证')")
        connection.execute("INSERT INTO collection_papers VALUES(1,1)")
    archive = tmp_path / "backup.zip"
    desktop_backup.create(root, archive)
    restored = desktop_backup.restore(archive, tmp_path, "restored")
    with db.connect(tmp_path / "restored") as connection:
        assert connection.execute("SELECT collection_id,paper_id FROM collection_papers").fetchone()[:] == (1, 1)
        assert connection.execute("SELECT text_zh FROM translation_revisions").fetchone()[0] == "人工校订"
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not connection.execute("PRAGMA foreign_key_check").fetchone()
    assert restored["path"] == str(tmp_path / "restored")
