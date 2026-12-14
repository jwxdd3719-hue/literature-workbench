"""List query budgets, cache boundaries and order stability on synthetic libraries."""
import json
from contextlib import contextmanager
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app import db, library, organization, research
from app.config import Settings
from app.main import create_app
from test_workspace import insert_papers


def seed(root):
    db.initialize(root)
    insert_papers(root, 58)
    with db.connect(root) as conn:
        research.publish(conn, {}, dict(rows=[dict(path=["Domain", "Topic"])]))
        key = conn.execute("SELECT id FROM research_nodes WHERE level=1").fetchone()[0]
        conn.execute("INSERT INTO research_links SELECT id,?,1,'core',1 FROM papers", (key,))
        category = conn.execute("INSERT INTO categories(name,normalized_name) VALUES('C','c')").lastrowid
        conn.execute("UPDATE papers SET category_id=?, title_zh='same', created_at='2020-01-01'", (category,))
        conn.execute("UPDATE research_state SET mode='legacy'")
        organization.replace_tags(conn, 1, ["Z", "a"], "user")
        conn.execute("INSERT INTO import_batches VALUES(1,NULL,'fixture',1,'2026-01-01T00:00:00Z')")
        conn.execute("""INSERT INTO import_files(id,batch_id,ordinal,original_name,byte_size,state,stage,paper_id)
            VALUES(1,1,1,'1.pdf',100,'succeeded','complete',1)""")
        conn.executemany("INSERT INTO jobs(import_file_id,paper_id,type,status) VALUES(1,1,?,?)",
                         [("reading_notes", "failed"), ("reading_notes", "succeeded"),
                          ("abstract_translate", "failed")])
    return key


def test_page_budget_and_equivalence(tmp_path):
    seed(tmp_path)
    statements = []

    @contextmanager
    def trace(path, **options):
        with db.connect(path, **options) as conn:
            conn.set_trace_callback(statements.append)
            yield conn

    with patch.object(library, "connect", trace):
        page = library.list_papers(tmp_path, sort="oldest", workspace=True)
    first = page["items"][0]
    assert first["review_state"] == "needs_attention"
    assert [item["name"] for item in first["tags"]] == ["a", "Z"]
    assert first["category"] == {"id": 1, "name": "C", "active": True}
    assert page["items"][1]["tags"] == []
    assert page["items"][1]["review_state"] == "not_started"
    reads = [s for s in statements if s.lstrip().upper().startswith(("SELECT ", "WITH "))]
    assert len(reads) <= 20


def test_counts_scope_session_and_external_writes(tmp_path):
    topic = seed(tmp_path)
    from app.topic_cache import observe_library
    def page(**kw):
        return library.list_papers(tmp_path, workspace=True, **kw)["topic_counts"]

    with patch.object(research, "topic_counts", wraps=research.topic_counts) as count:
        with observe_library(tmp_path):
            # Exercise the same observer without asynchronous startup writes.
            start = count.call_count
            assert page()[topic] == 58
            assert page(offset=50, sort="title")[topic] == 58
            assert page(research_filter=json.dumps({"topics": [topic]}))[topic] == 58
            assert count.call_count == start + 1
            assert page(tag_ids=[1])[topic] == 1
            with db.connect(tmp_path) as conn:
                organization.replace_tags(conn, 1, [], "user")
            assert page(tag_ids=[1]) == {}
            library.archive_paper(tmp_path, 1, True)
            assert page()[topic] == 57
            with db.connect(tmp_path) as conn:
                conn.execute("DELETE FROM research_links WHERE paper=2")
            assert page()[topic] == 56
        with observe_library(tmp_path):
            start = count.call_count
            assert page()[topic] == 56
            assert count.call_count == start + 1


@pytest.mark.parametrize("sort", ["newest", "oldest", "title"])
def test_anchor_ties_missing_and_offset(tmp_path, sort):
    seed(tmp_path)
    def page(**kw):
        return library.list_papers(tmp_path, sort=sort, limit=10, workspace=True, **kw)
    ordered = list(range(1, 59))
    if sort == "newest":
        ordered.reverse()
    for index in (0, 9, 10, 57):
        found = page(anchor_id=ordered[index])
        start = index // 10 * 10
        assert found["offset"] == start
        assert [r["id"] for r in found["items"]] == ordered[start:start + 10]
    library.archive_paper(tmp_path, 1, True)
    assert page(anchor_id=1, offset=400)["offset"] == 50


def test_local_rules_do_not_block_edits_or_publish_stale_suggestions(tmp_path, monkeypatch):
    from app import research_review

    db.initialize(tmp_path)
    insert_papers(tmp_path, 2)
    with db.connect(tmp_path) as conn:
        research.publish(conn, {}, dict(rows=[dict(path=["Domain", "Paper"])]))
    local = research_review.local
    edits = []

    def edit_while_matching(*args):
        if not edits:
            with db.connect(tmp_path) as editor:
                editor.execute("PRAGMA busy_timeout=100")
                editor.execute("UPDATE research_state SET rev=rev+1 WHERE paper=1")
                edits.append(True)
        return local(*args)

    monkeypatch.setattr(research_review, "local", edit_while_matching)
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        route = "/api/v1/research"
        state = client.get(route).json()
        response = client.post(route, json=dict(action="local", papers=[1, 2],
                                                 session=state["session"], version=state["version"]))
        assert response.status_code == 200
        assert edits and response.json().get("pending") == 1
        assert sum(response.json().values()) == 2
        with db.connect(tmp_path) as conn:
            assert [r[0] for r in conn.execute("SELECT paper FROM research_suggestions")] == [2]

def test_local_cancel_retains_committed_chunk_and_reuses_on_restart(tmp_path, monkeypatch):
    from app import research_local, research_review

    db.initialize(tmp_path)
    insert_papers(tmp_path, 3)
    with db.connect(tmp_path) as conn:
        research.publish(conn, {}, dict(rows=[dict(path=["Domain", "Paper"])]))
    monkeypatch.setattr(research_local, "CHUNK", 2)
    local = research_review.local
    seen = []
    app = create_app(Settings(data_dir=tmp_path))

    def stop_after_chunk(*args):
        seen.append(True)
        if len(seen) == 3:
            with db.connect(tmp_path) as conn:
                run, done = conn.execute("SELECT id,done FROM research_runs WHERE kind='local'").fetchone()
                assert done == 2
            app.state.research_model.control(run, "revoke")
        return local(*args)

    monkeypatch.setattr(research_review, "local", stop_after_chunk)
    with TestClient(app) as client:
        route = "/api/v1/research"
        state = client.get(route).json()
        cmd = dict(action="local", papers=[1, 2, 3], session=state["session"], version=state["version"])
        assert client.post(route, json=cmd).status_code == 409
        with db.connect(tmp_path) as conn:
            assert tuple(conn.execute("SELECT done,status FROM research_runs WHERE kind='local'").fetchone()) == (2, "cancelled")
        assert client.post(route, json=cmd).json() == {"reused": 2, "pending": 1}
