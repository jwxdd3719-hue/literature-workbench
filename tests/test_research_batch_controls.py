import asyncio
import hashlib
import json
import sqlite3
from io import BytesIO

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.datastructures import UploadFile

from app import db, research
from app.config import Settings
from app.main import create_app
from app.model_client import ModelClient
from app.model_connections import ModelBinding
from app.research_model import RequestError
from app.research_review import analyze, pending, record, source
from test_research_model import make, run
from test_research_review import setup
from test_research_phase1_followup import seed_legacy

URL="/api/v1/research"


def command(client,action,**values):
    view=client.get(URL).json()
    return client.post(URL,json={"session":view["session"],"version":view["version"],"action":action,**values})


def test_c08_unresolved_filter_correction_stays_local_and_quote_deduplicates(tmp_path):
    gateway,calls,_=make(tmp_path,count=2)
    with db.connect(tmp_path) as c:
        research.publish(c,research.nodes(c),{"rows":[{"path":["PRIVATE_A","同名"]},{"path":["PRIVATE_B","同名"]}]})

    def respond(request):
        fields=json.loads(json.loads(request.content)["messages"][1]["content"])
        assert fields=={"instruction":"研究同名"}
        calls.append(fields)
        answer={"title":None,"author":"Example","category":None,"tags":[],"unsupported":False}
        return httpx.Response(200,json={"choices":[{"finish_reason":"stop","message":{"content":json.dumps(answer)}}]})

    gateway.client=ModelClient(gateway.settings,httpx.MockTransport(respond))
    with TestClient(create_app(Settings(tmp_path,doi_enabled=False))) as client:
        client.app.state.research_model=gateway
        session=client.get(URL).json()["session"]
        def filter_request(**fields):
            return client.post(URL+"/filter",json={"session":session,**fields}).raise_for_status().json()
        parsed=filter_request(instruction="标题包含 Paper、研究同名",local=True)
        assert parsed["title"]=="Paper" and parsed["unresolved"][0]["text"]=="研究同名"
        canceled=filter_request(instruction="研究同名",ceiling=20000)
        assert canceled["requests"]==1 and not calls
        quote=filter_request(instruction="研究同名",ceiling=20000)
        assert filter_request(token=quote["token"])["author"]=="Example"
        assert filter_request(instruction="研究同名",ceiling=20000)["reused"]
        corrected=filter_request(instruction="标题包含 Paper、研究PRIVATE_A / 同名",local=True)
        assert corrected["title"]==parsed["title"] and len(corrected["research"]["topics"])==1 and not corrected["unresolved"]
        assert len(calls)==1


def test_b10_review_freezes_81_and_skips_3(tmp_path):
    tree,_=setup(tmp_path,83)
    with TestClient(create_app(Settings(tmp_path,doi_enabled=False))) as client:
        plan=command(client,"review-freeze",decision="accept",
                     scope={"kind":"filter","filters":{"query":"Paper"},"exclude":[82,83]}).json()
        assert plan["count"]==81 and set(plan["papers"])==set(range(1,82))
        with db.connect(tmp_path) as c:
            for pid in range(1,4):
                research.assign(c,tree,1,pid,{"rev":0,"links":[]})
            seed_legacy(c,3,first=84)
            c.execute("UPDATE papers SET title='Paper new' WHERE id>=84")
            c.execute("UPDATE research_state SET mode='open' WHERE paper>=84")
            analyze(c,[84,85,86],tree,1)
        assert command(client,"review-submit",plan=plan["id"],items=[]).status_code==409
        result=command(client,"review-submit",plan=plan["id"]).json()
        assert set(result["applied"])==set(range(4,82))
        assert {x["paper"] for x in result["skipped"]}=={1,2,3}
    with db.connect(tmp_path) as c:
        assert not c.execute("SELECT 1 FROM research_links WHERE paper>=82").fetchone()
        assert not c.execute("SELECT 1 FROM research_calls").fetchone()


def test_b11_frozen_retry_after_restart_and_conditional_undo(tmp_path):
    tree,_=setup(tmp_path,4)
    cfg=Settings(tmp_path,doi_enabled=False)
    with TestClient(create_app(cfg)) as client:
        with db.connect(tmp_path) as c:
            c.execute("""CREATE TRIGGER fixture_review_failure BEFORE INSERT ON research_links
                WHEN NEW.paper=3 BEGIN SELECT RAISE(ABORT,'synthetic'); END""")
        items=client.get(URL+"/suggestions").json()["items"]
        plan=command(client,"review-freeze",decision="accept",items=items).json()
        one=command(client,"review-submit",plan=plan["id"]).json()
        assert set(one["applied"])=={1,2,4}
        assert one["skipped"][0]["paper"]==3
        other=TestClient(client.app)
        assert not command(other,"review-submit",plan=plan["id"]).json()["applied"]
        other.close()
    with db.connect(tmp_path) as c:
        c.execute("DROP TRIGGER fixture_review_failure")
    with TestClient(create_app(cfg)) as client:
        again=command(client,"review-submit",plan=plan["id"]).json()
        assert again["applied"]==[3] and one["batch"]==again["batch"]
        with db.connect(tmp_path) as c:
            research.assign(c,tree,1,1,{"rev":1,"links":[]})
        undone=command(client,"review",decision="undo",batch=one["batch"]).json()
        assert set(undone["applied"])=={2,3,4} and undone["skipped"][0]["paper"]==1
        assert command(client,"review-submit",plan=plan["id"]).status_code==409


def test_b12_per_target_reject_survives_new_binding_and_reconsider_is_local(tmp_path):
    from app import imports
    from test_tex_tasks import paper_content

    gateway,calls,_=make(tmp_path,count=1)
    contents=paper_content()
    (tmp_path/"pdfs"/"1.pdf").write_bytes(contents)
    with db.connect(tmp_path) as c:
        c.execute("UPDATE papers SET sha256=?,byte_size=? WHERE id=1",(hashlib.sha256(contents).hexdigest(),len(contents)))
        tree=research.nodes(c)
        core=next(n["id"] for n in tree.values() if n["level"]==1)
        other=next(n["id"] for n in tree.values() if n["level"]==2)
        row,_=source(c,1)
        record(c,row,"synthetic-combination",{"links":[{"topic":core,"role":"core","terms":[]},
            {"topic":other,"role":"related","terms":[]}]}, "model",1)
    with TestClient(create_app(Settings(tmp_path,doi_enabled=False))) as client:
        def suggestions():
            return client.get(URL+"/suggestions").json()
        item=suggestions()["items"][0]
        command(client,"reject-target",paper=1,id=item["id"],generation=item["generation"],target="node:"+other).raise_for_status()
        assert [x["topic"] for x in suggestions()["items"][0]["links"]]==[core]
        file=UploadFile(BytesIO(contents),filename="duplicate.pdf")
        imports.accept_upload(tmp_path,[file],10**7,"repeat",classify=True)
        worker=imports.ImportWorker(gateway.settings)
        if row:=worker.claim():
            worker.process(row)
        assert [item["target"] for item in suggestions()["target_refusals"]]==["node:"+other]
        gateway.catalog.binding=ModelBinding(connection_id="alternate",version=2,model="alternate")
        gateway.rates[("alternate",2,"alternate")]=next(iter(gateway.rates.values()))
        quote=gateway.preview("s",[1],90000)
        assert quote["binding"]["model"]=="alternate"
        assert {x["level"] for x in quote["items"][0]["candidates"]}=={1}
        item=suggestions()["items"][0]
        command(client,"reject-target",paper=1,id=item["id"],generation=item["generation"],target="node:"+core).raise_for_status()
        assert not gateway.preview("s",[1],90000)["requests"]
        command(client,"reconsider-target",paper=1,target="node:"+other).raise_for_status()
        result=suggestions()
        assert [x["target"] for x in result["target_refusals"]]==["node:"+core]
        assert [x["topic"] for x in result["items"][0]["links"]]==[other]
        assert not calls
    with db.connect(tmp_path) as c:
        assert not c.execute("SELECT 1 FROM research_links").fetchone()
        assert c.execute("SELECT count(*) FROM research_target_refusal_events").fetchone()[0]==3
        assert c.execute("SELECT count(*) FROM papers").fetchone()[0]==1
        assert c.execute("SELECT state FROM import_files").fetchone()[0]=="duplicate"


def test_022_preserves_historical_target_refusals(tmp_path,monkeypatch):
    from app import research_refusals
    from test_research_core import old,insert_papers

    root,_=old(tmp_path,monkeypatch,21)
    insert_papers(root,1)
    with db.connect(root) as c:
        research.publish(c,{},dict(rows=[dict(path=["甲","网络"]),dict(path=["乙","方法"])]))
        tree=research.nodes(c)
        a,b=[key for key in tree if tree[key]["level"]==1]
        paper,_=source(c,1)
        before=research.state(c,1,tree)
        result={"links":[{"topic":a,"role":"core","terms":[]},{"topic":b,"role":"related","terms":[]}]}
        c.execute("INSERT INTO research_reviews(id,token,action) VALUES(1,'old','reject')")
        c.execute("""INSERT INTO research_suggestions(id,paper,fingerprint,signature,version,rev,epoch,status,origin,result)
            VALUES(1,1,'historic-fingerprint','historic-signature',1,?,?,'rejected','model',?)""",
            (paper["rev"],paper["epoch"],db.dump(result)))
        c.execute("INSERT INTO research_decisions VALUES(1,1,1,?,?,'reject',0)",
                  (db.dump([before,"pending"]),db.dump(before)))
        c.execute("INSERT INTO research_refusals VALUES(1,'historic-signature',1)")
    migrate=research_refusals.migrate_decisions
    def interrupted(c):
        migrate(c)
        raise sqlite3.IntegrityError("synthetic migration interruption after backfill")
    with monkeypatch.context() as patch:
        patch.setattr(research_refusals,"migrate_decisions",interrupted)
        with pytest.raises(sqlite3.IntegrityError,match="synthetic migration interruption"):
            db.initialize(root)
    with db.connect(root) as c:
        assert c.execute("PRAGMA user_version").fetchone()[0]==21
        assert not c.execute("SELECT 1 FROM sqlite_master WHERE name='research_target_refusals'").fetchone()
        assert c.execute("SELECT signature FROM research_refusals").fetchone()[0]=="historic-signature"
    db.initialize(root)
    db.initialize(root)
    with TestClient(create_app(Settings(root,doi_enabled=False))) as client:
        current=client.get(URL+"/suggestions").json()
        assert {item["target"] for item in current["target_refusals"]}=={"node:"+a,"node:"+b}
        assert command(client,"reconsider",paper=1,batch=1,id=1).status_code==409
        command(client,"reconsider-target",paper=1,target="node:"+b).raise_for_status()
        current=client.get(URL+"/suggestions").json()
        assert [item["target"] for item in current["target_refusals"]]==["node:"+a]
        assert [link["topic"] for link in current["items"][0]["links"]]==[b]
    with db.connect(root) as c:
        assert c.execute("PRAGMA user_version").fetchone()[0]==31
        assert not c.execute("PRAGMA foreign_key_check").fetchall()
        assert not c.execute("SELECT 1 FROM research_calls").fetchone()
        assert not c.execute("SELECT 1 FROM research_links").fetchone()


def test_frozen_collection_filter_domain_and_recheck_scopes(tmp_path):
    tree,_=setup(tmp_path,5)
    with TestClient(create_app(Settings(tmp_path,doi_enabled=False))) as client:
        parent=client.post("/api/v1/collections",json={"name":"父"}).json()["id"]
        child=client.post("/api/v1/collections",json={"name":"子","parent_id":parent}).json()["id"]
        with db.connect(tmp_path) as c:
            c.execute("INSERT INTO collection_papers(paper_id,collection_id) VALUES(1,?),(2,?)",(parent,child))
            topic=next(node for node in tree.values() if node["level"]==1)
            research.assign(c,tree,1,1,{"rev":0,"links":[{"topic":topic["id"],"role":"core"}]})
        for scope,ids in (
            ({"kind":"collection","collection":parent},[1,2]),
            ({"kind":"filter","filters":{"query":"Paper","collection_id":parent},"exclude":[2]},[1]),
            ({"kind":"domain","domain":topic["parent"]},[1]),
            ({"kind":"recheck"},[1]),
            ({"kind":"unclassified","exclude":[3]},[2,4,5]),
        ):
            assert command(client,"scope-preview",scope=scope).json()["papers"]==ids


def test_c03_c04_c05_per_library_caps_and_manual_reconciliation(tmp_path):
    a,calls,flags=make(tmp_path/"a",60000,count=3)
    b,others,_=make(tmp_path/"b",60000,ledger=a.ledger,count=2)
    a.set_budget("CNY",20000,2)
    b.set_budget("CNY",40000,2)
    flags.append("timeout")
    run(a,[1])
    flags.clear()
    run(a,[2])
    assert len(calls)==1
    run(b,[1])
    assert len(others)==1
    with sqlite3.connect(a.ledger.path) as log:
        log.execute("UPDATE holds SET month='2020-01' WHERE state='unknown'")
    original=a.billing_view()["ledger"]
    call=original["calls"][0]
    assert call["local_state"]=="unknown" and original["totals"][0]["amount"]==20000
    assert b.billing_view()["ledger"]["calls"][0]["id"]!=call["id"]
    with TestClient(create_app(Settings(a.root,doi_enabled=False))) as client:
        client.app.state.research_model.ledger=a.ledger
        wrong=command(client,"billing-reconcile",call=call["id"],amount=20001,proof="simulated invoice")
        assert wrong.status_code==409
        verified=command(client,"billing-reconcile",call=call["id"],amount=12000,proof="simulated invoice")
        assert verified.json()["ledger"]["calls"][0]["amount"]==12000
        assert command(client,"billing-reconcile",call=call["id"],amount=12000,proof="simulated invoice").status_code==200
        assert command(client,"billing-reconcile",call=call["id"],amount=0,proof="changed").status_code==409
    assert not a.preview("s",[1],90000)["requests"] and len(calls)==1
    with db.connect(a.root) as c:
        assert tuple(c.execute("SELECT state,reserve FROM research_calls").fetchone())==("unknown",20000)
    a.ledger.identity="wrong-instance"
    try:
        a.preview("s",[3],50000)
    except RequestError as error:
        assert "实例不符" in str(error)
    else:
        raise AssertionError("incorrect ledger identity was accepted")


def test_c01_quote_keeps_original_scope_after_new_rows_arrive(tmp_path):
    gateway,calls,_=make(tmp_path,count=2)
    with TestClient(create_app(Settings(tmp_path,doi_enabled=False))) as client:
        client.app.state.research_model=gateway
        quote=command(client,"quote",scope={"kind":"unclassified","exclude":[2]},ceiling=100000).json()
        assert quote["papers"]==[1]
        with db.connect(tmp_path) as c:
            seed_legacy(c,1,first=9)
            c.execute("UPDATE research_state SET mode='open' WHERE paper=9")
        job=command(client,"confirm",token=quote["token"]).json()
        assert command(client,"confirm",token=quote["token"]).json()==job
        asyncio.run(gateway.step(job))
        assert len(calls)==1
        assert gateway.preview("s",[1],90000)["reuse"]==[1]
        with db.connect(tmp_path) as c:
            assert [r[0] for r in c.execute("SELECT paper FROM research_items")]==[1]
