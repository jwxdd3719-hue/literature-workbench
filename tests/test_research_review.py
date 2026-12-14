import pytest
from app import db,research
from app import research_review as r
from test_workspace import insert_papers


def setup(root,count=6):
    db.initialize(root)
    insert_papers(root,count)
    with db.connect(root) as c:
        research.publish(c,{},dict(rows=[dict(path=["A","Paper"]),dict(path=["B","Other"])]))
        tree=research.nodes(c)
        result=r.analyze(c,range(1,count+1),tree,1)
        assert result=={"pending":count}
        assert r.analyze(c,[1],tree,1)=={"reused":1}
        return tree,r.pending(c)


def test_cross_page(tmp_path):
    tree,items=setup(tmp_path,83)
    cmd=dict(version=1,decision="accept",items=items[2:],token="batch")
    with db.connect(tmp_path) as c:
        for i in [1,2,3]:
            research.assign(c,tree,1,i,{"rev":0,"links":[]})
        for i in range(84,87):
            c.execute("""INSERT INTO papers(id,original_name,pdf_relpath,sha256,byte_size,page_count,title,
                       authors_json,author_keywords_json,field_states_json,parser_version,parse_state,storage_state)
                   VALUES(?,?,?, ?,100,1,'Paper','[]','[]','{}','fixture','ready','ready')""",
                      (i,str(i),f"pdfs/{i}.pdf",r.digest(i)))
        r.analyze(c,[84,85,86],tree,1)
    result=r.review(tmp_path,cmd)
    assert len(result["applied"])==78 and len(result["skipped"])==3
    assert not r.review(tmp_path,cmd)["applied"]
    with db.connect(tmp_path) as c:
        assert c.execute("SELECT count(*) FROM research_links").fetchone()[0]==78
        assert c.execute("SELECT count(*) FROM research_decisions").fetchone()[0]==78
        assert len(r.pending(c))==5


def test_failure_and_undo(tmp_path):
    tree,items=setup(tmp_path)
    cmd=dict(version=1,decision="accept",items=items,token="batch")
    with db.connect(tmp_path) as c:
        c.execute("""CREATE TRIGGER fail BEFORE INSERT ON research_links WHEN new.paper=3
                     BEGIN SELECT raise(ABORT,'fixture'); END""")
    assert len(r.review(tmp_path,cmd)["applied"])==5
    with db.connect(tmp_path) as c:
        c.execute("DROP TRIGGER fail")
    db.initialize(tmp_path)
    result=r.review(tmp_path,cmd)
    assert result["applied"]==[3]
    with db.connect(tmp_path) as c:
        research.assign(c,tree,1,1,dict(rev=1,links=[]))
    result=r.review(tmp_path,dict(version=1,decision="undo",batch=result["batch"]))
    assert len(result["applied"])==5 and len(result["skipped"])==1
    with db.connect(tmp_path) as c:
        assert research.state(c,1)["mode"]=="cleared"
        assert len(r.pending(c))==5
        assert research.state(c,3)["rev"]==2


def test_rejection_and_rules(tmp_path):
    tree,items=setup(tmp_path,1)
    result=r.review(tmp_path,dict(version=1,decision="reject",items=items,token="reject"))
    assert result["applied"]==[1]
    with db.connect(tmp_path) as c:
        assert r.analyze(c,[1],tree,1)=={"rejected":1}
        assert not r.pending(c)
    assert r.review(tmp_path,dict(version=1,decision="undo",batch=result["batch"]))["applied"]==[1]
    with db.connect(tmp_path) as c:
        assert len(r.pending(c))==1
        research.publish(c,tree,dict(rows=[dict(path=["X"])]))
        assert not r.pending(c)
    with pytest.raises(r.RequestError):
        r.review(tmp_path,dict(version=1,decision="accept",items=items,token="stale"))


def test_reconsider_one(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    tree,items=setup(tmp_path,2)
    app=FastAPI()
    research.mount(app,tmp_path,"/api")
    with TestClient(app) as client:
        url="/api/research"
        result=client.get(url).json()
        cmd=dict(version=1,session=result["session"])
        answer=client.post(url,json=cmd|dict(action="review",decision="reject",items=items,token="two")).json()
        rejected=client.get(url+"/suggestions").json()["refused"]
        assert len(rejected)==2
        row=rejected[0]
        client.post(url,json=cmd|dict(action="reconsider",id=row["id"],paper=row["paper"],batch=row["batch"])).raise_for_status()
        remaining=client.get(url+"/suggestions").json()
        assert len(remaining["refused"])==1 and remaining["items"][0]["paper"]==row["paper"]
        assert client.post(url,json=cmd|dict(action="review",decision="undo",batch=answer["batch"])).json()["applied"]==[rejected[1]["paper"]]
        assert not client.get(url+"/suggestions").json()["refused"]

