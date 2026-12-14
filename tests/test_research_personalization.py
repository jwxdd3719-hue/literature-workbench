from datetime import date

import pytest
from fastapi.testclient import TestClient

from app import db, research, research_calendar, research_insights
from app.config import Settings
from app.errors import RequestError
from app.main import create_app
from app.research_review import pending, record, source
from app.research_review import digest
from test_research_batch_controls import command
from test_research_core import old
from test_research_review import setup


def test_calendar_defaults_legacy_off_and_stable_month_end(tmp_path,monkeypatch):
    fresh=tmp_path/"fresh"
    db.initialize(fresh)
    legacy,_=old(tmp_path/"historic",monkeypatch,23)
    db.initialize(legacy)
    with db.connect(legacy) as c:
        assert tuple(c.execute("SELECT months,due FROM research_preferences").fetchone())==(0,None)
    assert research_calendar.add_months(date(2024,1,31),1)==date(2024,2,29)
    assert research_calendar.add_months(date(2025,1,31),1)==date(2025,2,28)
    with db.connect(fresh) as c:
        assert c.execute("SELECT months FROM research_preferences").fetchone()[0]==3
        research_calendar.configure(c,1,date(2024,1,31))
        research_calendar.respond(c,"later","2024-02-29",date(2024,2,29))
        assert tuple(c.execute("SELECT due,cycle_due,anchor_day FROM research_preferences").fetchone())==("2024-03-07","2024-02-29",31)
        with pytest.raises(RequestError):
            research_calendar.respond(c,"done","2024-02-29",date(2024,3,7))
        research_calendar.respond(c,"done","2024-03-07",date(2024,3,7))
        assert c.execute("SELECT due FROM research_preferences").fetchone()[0]=="2024-03-31"
        research_calendar.configure(c,12,date(2024,2,29))
        research_calendar.respond(c,"ignore","2025-02-28",date(2027,2,28))
        assert c.execute("SELECT due FROM research_preferences").fetchone()[0]=="2028-02-29"
        research_calendar.configure(c,0,date(2027,2,28))
        assert not c.execute("SELECT 1 FROM research_calls").fetchone()
    db.initialize(fresh)
    with db.connect(fresh) as c:
        assert tuple(c.execute("SELECT months,due FROM research_preferences").fetchone())==(0,None)


def test_removing_example_preserves_unrelated_local_case(tmp_path):
    tree,_=setup(tmp_path,4)
    topic=next(key for key in tree if tree[key]["level"]==1)
    with db.connect(tmp_path) as c:
        for pid in (1,2):
            research.assign(c,tree,1,pid,{"rev":0,"links":[{"topic":topic,"role":"core"}]})
            research_insights.example(c,{"paper":pid,"rev":1,"op":"add"})
        for pid,example in ((3,1),(4,2)):
            paper,_=source(c,pid)
            record(c,paper,f"fixture-case-{pid}",{"links":[{"topic":topic,"role":"core","terms":[]}],
                "case_source":example},"case",1)
        research_insights.example(c,{"paper":1,"rev":1,"op":"disable"})
        assert [item["paper"] for item in pending(c) if item["origin"]=="case"]==[4]
        research_insights.example(c,{"paper":1,"rev":1,"op":"delete"})
        assert [row[0] for row in c.execute("SELECT paper FROM research_examples")]==[2]
        assert [row[0] for row in c.execute("SELECT paper FROM research_suggestions WHERE origin='case'")]==[4]
        assert c.execute("SELECT count(*) FROM papers").fetchone()[0]==4
        assert c.execute("SELECT count(*) FROM research_links").fetchone()[0]==2
        assert not c.execute("SELECT 1 FROM research_calls").fetchone()


def test_manual_drop_freeze_related_shift_protection_cross_library_and_undo(tmp_path):
    root=tmp_path/"first"
    tree,_=setup(root,5)
    a,b=[node["id"] for node in tree.values() if node["level"]==1]
    with db.connect(root) as c:
        for paper,links in ((2,[{"topic":a,"role":"core"}]),(3,[{"topic":b,"role":"core"}]),(4,[])):
            research.assign(c,tree,1,paper,{"rev":0,"links":links})
    with TestClient(create_app(Settings(root,doi_enabled=False))) as client:
        assert command(client,"review",decision="manual-drop",items=[],token="raw").status_code==409
        plan=command(client,"drop-preview",topic=b,papers=[1,2,3,4,5,2]).raise_for_status().json()
        assert plan["counts"]=={"core":2,"related":1,"duplicate":1,"locked":1}
        assert [row["paper"] for row in plan["skipped"]]==[3,4]
        assert plan["id"] not in {row["id"] for row in client.get("/api/v1/research/suggestions").json()["plans"]}
        with TestClient(create_app(Settings(tmp_path/"other",doi_enabled=False))) as other:
            assert command(other,"review-submit",plan=plan["id"]).status_code==409
        with db.connect(root) as c:
            research.assign(c,tree,1,5,{"rev":0,"links":[]})
        reply=command(client,"review-submit",plan=plan["id"]).raise_for_status().json()
        assert reply["applied"]==[1,2] and [item["paper"] for item in reply["skipped"]]==[3,4,5]
        replay=command(client,"review-submit",plan=plan["id"]).json()
        assert not replay["applied"] and len(replay["skipped"])==5
        with db.connect(root) as c:
            assert {link["topic"]:link["role"] for link in research.state(c,2,tree)["links"]}=={a:"core",b:"related"}
            research.assign(c,tree,1,2,{"rev":2,"links":[]})
        undo=command(client,"review",decision="undo",batch=reply["batch"]).raise_for_status().json()
        assert undo["applied"]==[1] and [item["paper"] for item in undo["skipped"]]==[2]
        shift=command(client,"drop-preview",topic=a,papers=[3],replace=True).json()
        assert shift["counts"]=={"replace":1}
        command(client,"review-submit",plan=shift["id"]).raise_for_status()
        assert command(client,"drop-preview",topic=b,papers=[1],revisions={"1":0}).json()["counts"]=={"locked":1}
        with db.connect(root) as c:
            research.publish(c,tree,{"changes":[tree[b]|{"active":False}]})
        assert command(client,"drop-preview",topic=b,papers=[1]).status_code==409
    with db.connect(root) as c:
        assert {link["topic"]:link["role"] for link in research.state(c,3,tree)["links"]}=={a:"core",b:"related"}
        assert research.state(c,2,tree)["mode"]=="cleared"
        assert not c.execute("SELECT 1 FROM research_calls").fetchone()


def test_manual_order_is_local_and_does_not_change_scheme_or_suggestions(tmp_path):
    tree,items=setup(tmp_path,2)
    domains=[node["id"] for node in tree.values() if node["level"]==0]
    with TestClient(create_app(Settings(tmp_path,doi_enabled=False))) as client:
        result=command(client,"reorder",anchor=domains[1],before=domains,order=domains[::-1]).raise_for_status().json()
        assert result=={domains[1]:0,domains[0]:1}
        assert command(client,"reorder",anchor=domains[1],before=domains,order=domains[::-1]).status_code==409
        assert client.get("/api/v1/research").json()["version"]==1
    db.initialize(tmp_path)
    with db.connect(tmp_path) as c:
        assert research.tree_order(c)==result
        assert pending(c)==items
        assert not c.execute("SELECT 1 FROM research_calls").fetchone()


def test_create_term_binds_to_the_papers_existing_second_level(tmp_path):
    tree,_=setup(tmp_path,2)
    with db.connect(tmp_path) as c:
        research.publish(c,tree,{"rows":[{"path":["A","Paper","选中二级"]},{"path":["B","Other","另一二级"]}]})
        tree=research.nodes(c)
        selected,other=[key for key in tree if tree[key]["level"]==2]
        research.assign(c,tree,2,1,{"rev":0,"links":[{"topic":selected,"role":"core"}]})
        from app.organization import replace_tags
        replace_tags(c,1,["自由标签"],"user")
    with TestClient(create_app(Settings(tmp_path,doi_enabled=False))) as client:
        assert command(client,"term-create",paper=1,topic=other,rev=1,name="恢复").status_code==409
        assert command(client,"term-create",paper=1,topic=selected,rev=0,name="恢复").status_code==409
        reply=command(client,"term-create",paper=1,topic=selected,rev=1,name="恢复").raise_for_status().json()
        assert reply["links"][0]["labels"]==["恢复"]
        assert command(client,"term-create",paper=1,topic=selected,rev=2,name="恢复").status_code==409
    with db.connect(tmp_path) as c:
        assert c.execute("SELECT max(id) FROM research_versions").fetchone()[0]==3
        assert tuple(c.execute("SELECT paper,topic FROM research_terms").fetchone())==(1,selected)
        assert c.execute("SELECT count(*) FROM paper_tags WHERE paper_id=1").fetchone()[0]==1
        assert not c.execute("SELECT 1 FROM research_calls").fetchone()


def test_restore_parent_and_order_preserves_referenced_changes(tmp_path):
    tree,_=setup(tmp_path,2)
    with db.connect(tmp_path) as c:
        research.publish(c,tree,{"rows":[{"path":["A","可移动独立主题"]},{"path":["A","后来关联主题"]}]})
        tree=research.nodes(c)
        first,second=[node["id"] for node in tree.values() if node["level"]==0]
        safe=next(node["id"] for node in tree.values() if node["name"]=="可移动独立主题")
        referenced=next(node["id"] for node in tree.values() if node["name"]=="后来关联主题")
        research.reorder(c,tree,{"anchor":second,"before":[first,second],"order":[second,first],"version":2})
        c.execute("UPDATE research_nodes SET parent=? WHERE id IN (?,?)",(second,safe,referenced))
        research.publish(c,tree,{})
        tree=research.nodes(c)
        research.assign(c,tree,3,1,{"rev":0,"links":[{"topic":referenced,"role":"core"}]})
        research.reorder(c,tree,{"anchor":first,"before":[second,first],"order":[first,second],"version":3})
        diff=research_insights.differences(c,tree,2)
        by_id={row["id"]:row for row in diff}
        blocked,=by_id[referenced]["fields"]
        assert blocked["field"]=="parent" and blocked["error"]
        with pytest.raises(RequestError):
            research_insights.restore(c,tree,{"target":2,"digest":digest(diff),"selected":[{"id":referenced,"fields":["parent"]}]})
        picks=[{"id":safe,"fields":["parent"]},{"id":first,"fields":["position"]},{"id":second,"fields":["position"]}]
        assert research_insights.restore(c,tree,{"target":2,"digest":digest(diff),"selected":picks})==4
        latest=research.nodes(c)
        assert latest[safe]["parent"]==first and latest[referenced]["parent"]==second
        assert research.tree_order(c)=={second:0,first:1}
        assert research.state(c,1,latest)["links"][0]["topic"]==referenced
        assert c.execute("SELECT max(version) FROM research_restores").fetchone()[0]==4
        assert not c.execute("SELECT 1 FROM research_calls").fetchone()
