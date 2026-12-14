"""Cross-feature release checks with temporary libraries only."""
import hashlib
import pytest
from app import db,desktop_backup,research,organization
from app.research_preflight import inspect_copy
from test_research_core import old,insert_papers,seed_translation
from test_research_model import make,run


def test_014_preserves_full_business_tables(tmp_path,monkeypatch):
    root,migrations=old(tmp_path,monkeypatch)
    insert_papers(root,3)
    seed_translation(root)
    version="b"*32
    directory=root/"tex-artifacts"/"1"/version
    directory.mkdir(parents=True)
    (directory/"translation.pdf").write_bytes(b"historical synthetic data")
    def summary(c, columns=None):
        tables=[r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'research_%' AND name NOT IN ('legacy_job_holds','import_policy','sqlite_sequence')")]
        if columns is None:
            columns = {name: [row["name"] for row in c.execute(f'PRAGMA table_info("{name}")')] for name in tables}
        return {name: [tuple(row[field] for field in fields) for row in c.execute(f'SELECT * FROM "{name}"')]
                for name, fields in columns.items()}
    with db.connect(root) as c:
        c.execute("INSERT INTO collections(name,normalized_name) VALUES('folder','folder')")
        c.execute("INSERT INTO collection_papers VALUES(1,1)")
        c.execute("UPDATE papers SET archived_at=CURRENT_TIMESTAMP WHERE id=2")
        c.execute("INSERT INTO reading_notes(paper_id,model_name) VALUES(1,'fixture')")
        c.execute("INSERT INTO note_items(note_id,component,text_zh,state) VALUES(1,'method','人工核对','ready')")
        organization.replace_tags(c,1,["人工标签"],"user")
        c.execute("INSERT INTO tex_tasks(paper_id,source_sha256,plan_json,published_version) SELECT 1,sha256,'{}',? FROM papers WHERE id=1",(version,))
        c.execute("INSERT INTO translated_pdfs VALUES(1,?,CURRENT_TIMESTAMP)",(version,))
        c.execute("INSERT INTO task_trash(source,record_id) VALUES('tex',1)")
        c.execute("INSERT INTO tex_operations(task_id,kind,remaining_json,state) VALUES(1,'translation','[]','succeeded')")
        c.execute("""INSERT INTO tex_usage(task_id,operation_id,phase,binding_json,scope_json,source,
            input_tokens,output_tokens,total_tokens,reserved_input,reserved_output)
            VALUES(1,1,'translation','{}','[]','api',13,7,20,25,15)""")
        columns = {name: [row["name"] for row in c.execute(f'PRAGMA table_info("{name}")')] for name in summary(c)}
        expected=summary(c, columns)
    before=inspect_copy(root,31)
    archive=tmp_path/"legacy.zip"
    desktop_backup.create(root,archive)
    for _ in range(2):
        db.initialize(root)
        with db.connect(root) as c:
            after=summary(c, columns)
            assert all(after[k]==v for k,v in expected.items())
            assert c.execute("PRAGMA user_version").fetchone()[0]==31
        assert inspect_copy(root,31)["files"]==before["files"]
    desktop_backup.restore(archive,tmp_path,"old-copy")
    with monkeypatch.context() as patch:
        patch.setattr(db,"ROOT",migrations.parent)
        db.initialize(tmp_path/"old-copy")
        with db.connect(tmp_path/"old-copy") as c:
            assert c.execute("PRAGMA user_version").fetchone()[0]==14
            assert summary(c)==expected
        with pytest.raises(RuntimeError):
            inspect_copy(root,14)
    assert inspect_copy(root,31)["version"]==31


@pytest.mark.parametrize("mode",["assign","remove"])
def test_late_manual_changes(tmp_path,mode):
    g,calls,flags=make(tmp_path)
    def change():
        with db.connect(tmp_path) as c:
            tree=research.nodes(c)
            topic=next(n["id"] for n in tree.values() if n["level"]==2)
            term=next(n["id"] for n in tree.values() if n["level"]==3)
            research.assign(c,tree,1,1,dict(links=[dict(topic=topic,role="core",terms=[term])],rev=0))
            organization.replace_tags(c,1,["人工"],"user")
            if mode=="remove":
                research.assign(c,tree,1,1,dict(links=[dict(topic=topic,role="core",terms=[])],rev=1))
                organization.replace_tags(c,1,[],"user")
    flags.append(change)
    run(g,[1])
    with db.connect(tmp_path) as c:
        assert len(calls)==1
        assert c.execute("SELECT state FROM research_items").fetchone()[0]=="stale"
        assert c.execute("SELECT count(*) FROM research_calls WHERE usage IS NOT NULL").fetchone()[0]==1
        assert c.execute("SELECT count(*) FROM paper_tags").fetchone()[0]==int(mode=="assign")
        assert len(research.state(c,1)["links"][0]["terms"])==int(mode=="assign")
        assert bool(research.state(c,1)["excluded"])==(mode=="remove")

