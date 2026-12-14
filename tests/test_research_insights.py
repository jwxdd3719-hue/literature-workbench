import sqlite3
import pytest
from app import db,research as a,research_review as r,research_insights as i,library
from test_research_review import setup


def test_examples(tmp_path):
    tree,items=setup(tmp_path)
    with db.connect(tmp_path) as c:
        c.execute("""UPDATE papers SET title='shared concepts',author_keywords_json='["fixture"]'""")
        a.assign(c,tree,1,1,dict(rev=0,links=items[0]["links"]))
        a.assign(c,tree,1,2,dict(rev=0,links=[]))
        assert i.potential(c)[0]["papers"]==[3,4,5,6]
        cmd=dict(paper=1,rev=1,op="add")
        i.example(c,cmd)
        assert r.analyze(c,[3],tree,1)=={"pending":1}
        assert r.pending(c,3)[0]["origin"]=="case"
        i.example(c,cmd|dict(op="disable"))
        assert not r.pending(c,3)
        i.example(c,cmd|dict(op="delete"))
        assert not c.execute("SELECT * FROM research_examples").fetchall()


def test_stats_history(tmp_path):
    tree,items=setup(tmp_path)
    x,y=[k for k,v in tree.items() if v["level"]==1]
    with db.connect(tmp_path) as c:
        a.assign(c,tree,1,1,dict(rev=0,links=[dict(topic=x,role="core"),dict(topic=y,role="related")]))
        stats=i.overview(c)
        assert stats["cross"][0]["count"]==1 and stats["totals"]["confirmed"]==1
        a.publish(c,tree,dict(changes=[tree[x]|dict(name="new")],rows=[dict(path=["added"])]))
        now=a.nodes(c)
        diff=i.differences(c,now,1)
        assert i.restore(c,now,dict(target=1,digest=r.digest(diff),selected=[x]))==3
        assert len(a.nodes(c))==5 and a.nodes(c)[x]==tree[x]
        assert len(a.state(c,1)["links"])==2
    assert library.list_papers(tmp_path,research_filter=db.dump(dict(topics=[x,y],unknown=True,all=True)))["total"]==1


def test_shadow_cannot_write_formal_assignment(tmp_path):
    tree, items = setup(tmp_path)
    with db.connect(tmp_path) as c:
        c.execute("""UPDATE research_suggestions SET origin='model',result=json_set(result,'$.match',0.99)""")
        c.execute("INSERT INTO research_shadow SELECT id,'fixture',.3 FROM research_suggestions")
        domain = a.path(tree, items[0]["links"][0]["topic"])[0]["id"]
        c.execute("INSERT INTO research_calibration VALUES(?,'fixture',1,200,200,0,.98,.2,1,0)", (domain,))
        assert not hasattr(i, "replay_calibrated")
        with pytest.raises(sqlite3.IntegrityError, match="retired"):
            c.execute("INSERT INTO research_reviews(action) VALUES('auto')")
        with pytest.raises(sqlite3.IntegrityError, match="retired"):
            c.execute("UPDATE research_state SET automatic=1 WHERE paper=1")
        assert not c.execute("SELECT * FROM research_links").fetchall()
        assert not c.execute("SELECT * FROM research_examples").fetchall()
        assert not c.execute("SELECT * FROM research_calls").fetchall()


def test_due_and_ignored_word(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    tree,items=setup(tmp_path)
    with db.connect(tmp_path) as c:
        c.execute("""UPDATE papers SET author_keywords_json='["signal"]'""")
        a.assign(c,tree,1,1,dict(rev=0,links=[]))
        c.execute("INSERT INTO research_exclusions VALUES(2,?)",(next(iter(tree)),))
    app=FastAPI()
    a.mount(app,tmp_path,"/api")
    with TestClient(app) as client:
        url="/api/research/insights"
        cmd=dict(version=1,session=client.get("/api/research").json()["session"])
        def read():
            return client.get(url).json()
        word=read()["potential"][0]
        assert word["papers"]==[3,4,5,6]
        client.post(url,json=cmd|dict(action="ignore",signature=word["signature"])).raise_for_status()
        assert not read()["potential"]
        for months in [3,6,0]:
            client.post(url,json=cmd|dict(action="reminder",months=months)).raise_for_status()
            reminder=read()["reminder"]
            assert reminder["months"]==months and bool(reminder["due"])==bool(months)
            if months:
                with db.connect(tmp_path) as c:
                    c.execute("UPDATE research_preferences SET due=date('now','localtime','-1 day')")
                assert read()["reminder"]["overdue"]==1
        with db.connect(tmp_path) as c:
            assert not c.execute("SELECT * FROM research_calls").fetchall()
            assert not c.execute("SELECT * FROM research_links").fetchall()
            assert r.version(c)==1


def test_history_guard_and_cross_year(tmp_path, monkeypatch):
    from test_research_core import old,insert_papers
    root, _ = old(tmp_path, monkeypatch, 18)
    insert_papers(root,7)
    with db.connect(root) as c:
        a.publish(c,{},dict(rows=[dict(path=["A","Paper"]),dict(path=["B","Other"])]))
        tree=a.nodes(c)
        x,y=[k for k,v in tree.items() if v["level"]==1]
        for n in range(2,8):
            a.publish(c,tree,dict(changes=[tree[x]|dict(name="name"+str(n))]))
            tree=a.nodes(c)
        assert r.version(c)==7
        for n in range(8,10):
            a.publish(c,tree,dict(changes=[tree[x]|dict(name="name"+str(n))]))
            tree=a.nodes(c)
        for pid in [1,2,3]:
            a.assign(c,tree,9,pid,dict(rev=0,links=[dict(topic=x,role="core"),dict(topic=y,role="related")]))
        c.execute("UPDATE papers SET year=2020 WHERE id<=2")
        c.execute("UPDATE papers SET archived_at=CURRENT_TIMESTAMP WHERE id=3")
        c.execute("UPDATE research_state SET automatic=1 WHERE paper=2")
        c.execute("UPDATE research_state SET mode='legacy' WHERE paper=4")
        for pid in (5,6):
            paper,_,choices,contents,key=r.inputs(c,tree,pid)
            payload=r.local(tree,choices,contents)
            c.execute("""INSERT INTO research_suggestions(paper,fingerprint,signature,version,rev,epoch,status,origin,result)
                VALUES(?,?,?,9,?,?,'insufficient','local',?)""",(pid,key,key,paper["rev"],paper["epoch"],db.dump(payload)))
    db.initialize(root)
    with db.connect(root) as c:
        diff=i.differences(c,tree,7)
        assert [diff[0][f]["name"] for f in ("old","base","now")]==["name7","name8","name9"]
        c.execute("INSERT INTO research_exclusions VALUES(4,?)",(x,))
        with pytest.raises(r.RequestError):
            i.restore(c,tree,dict(target=7,digest=r.digest(diff),selected=[x]))
        stats=i.overview(c)
        assert stats["cross"][0]["count"]==2 and stats["pending"]==2
        assert stats["totals"]==dict(confirmed=1,auto=1,history=1,none=3)
        cmd=dict(target=7,digest=r.digest(i.differences(c,tree,7)),selected=[x])
        assert i.restore(c,tree,cmd)==10 and len(a.state(c,2)["links"])==2
        assert a.nodes(c)[x]["name"]=="name7" and not r.pending(c)
        assert a.state(c,4)["excluded"]==[x]
    for auto in [True,False]:
        f={"topics":[x,y],"all":True,"auto":auto,"from":2020,"to":2020}
        assert library.list_papers(root,research_filter=db.dump(f))["total"]==1

