import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app import db, research
from app.config import Settings
from app.main import create_app
from app.model_client import ModelClient
from app.research_classification import decode, encode
from app.research_review import pending
from app.research_review import review
from test_research_model import make


def response(item, **changes):
    return {"id":item["id"], "status":"matched","core":item["candidates"][0]["id"],
            "alternatives":[],"related":[],"terms":[],"proposals":[]} | changes


def test_projection_uses_long_title_abstract_and_approved_standard(tmp_path):
    app,calls,_=make(tmp_path)
    with db.connect(tmp_path) as c:
        source=research.nodes(c)
        node=next(n for n in source.values() if n["level"]==1)
        research.publish(c,source,{"changes":[node|{"attrs":{"定义":"允许的规则","其他偏好":"PRIVATE_OTHER"}}]})
        c.execute("""UPDATE papers SET title='A very long synthetic bibliographic title',original_name='PRIVATE_FILE',
            authors_json='["PRIVATE_AUTHOR"]',year=1908,title_zh='PRIVATE_TRANSLATION' WHERE id=1""")
        c.execute("""INSERT INTO source_units(paper_id,kind,ordinal,original_text,page_from,page_to,parse_state,
                     issue_codes_json,locations_json,protected_spans_json)
                     VALUES(1,'abstract',0,'Author abstract',1,1,'ready','[]','[]','[]')""")
    quote=app.preview("s",[1],90000,abstract=True,standards=True)
    assert not calls
    assert quote["items"][0]["abstract"]=="Author abstract"
    asyncio.run(app.step(app.confirm("s",quote["token"])))
    rendered=json.dumps(calls[0],ensure_ascii=False)
    assert "允许的规则" in rendered and "Author abstract" in rendered
    assert not any(secret in rendered for secret in ("PRIVATE","1908","year","doi","basis","score"))
    with db.connect(tmp_path) as c:
        item=pending(c,1)[0]
        assert item["classification"]=="matched" and "reason" not in item
        assert not c.execute("SELECT 1 FROM research_links").fetchone()


def test_contract_rejects_reason_wrong_parent_and_cross_paper_token(tmp_path):
    make(tmp_path)
    with db.connect(tmp_path) as c:
        tree=research.nodes(c)
    choices={key:node for key,node in tree.items() if node["level"]}
    wire,codes=encode(tree,choices,{"title":"synthetic","author_keywords":[]},"item1")
    other,_=encode(tree,choices,{"title":"synthetic","author_keywords":[]},"item2")
    first,second,term=[candidate["id"] for candidate in wire["candidates"]]
    matched=response(wire,core=second,terms=[{"parent":second,"id":term}])
    assert decode(matched,wire,codes,tree)["links"][0]["terms"]==[codes[term]]
    ambiguous=response(wire,status="ambiguous",core=None,alternatives=[first,second])
    assert decode(ambiguous,wire,codes,tree)["classification"]=="ambiguous"
    for invalid in (matched|{"reason":"explanation"},matched|{"core":[first,second]},
        matched|{"core":other["candidates"][1]["id"]},
        matched|{"terms":[{"parent":first,"id":term}]}):
        with pytest.raises((ValueError,KeyError,research.RequestError)):
            decode(invalid,wire,codes,tree)


def test_major_proposals_are_grouped_and_create_does_not_assign(tmp_path):
    gateway,calls,_=make(tmp_path,count=3)
    with db.connect(tmp_path) as c:
        c.execute("UPDATE papers SET title='Independent literature area '||id WHERE id<3")
    def mock(request):
        data=json.loads(json.loads(request.content)["messages"][1]["content"])["items"]
        calls.append(data)
        answers=[response(item,status="no_fit",core=None,proposals=[{"level":1,
            "parent":next(x["id"] for x in item["candidates"] if x["level"]==0),"name":"Distinct field"}]) for item in data]
        return httpx.Response(200,json={"choices":[{"finish_reason":"stop","message":{"content":json.dumps({"items":answers})}}]})
    gateway.client=ModelClient(gateway.settings,httpx.MockTransport(mock))
    quote=gateway.preview("s",[1,2,3],90000,group=3,propose=True)
    assert [i["proposal_scope"] for i in quote["items"]] == ["unmatched-or-subtopics","unmatched-or-subtopics","subtopics"]
    job=gateway.confirm("s",quote["token"])
    asyncio.run(gateway.step(job))
    assert len(calls)==1
    with TestClient(create_app(Settings(tmp_path,doi_enabled=False))) as client:
        url="/api/v1/research"
        view=client.get(url).json()
        group,=client.get(url+"/candidates").json()["groups"]
        assert [paper["id"] for paper in group["papers"]]==[1,2]
        def send(action,**details):
            return client.post(url,json={"action":action,"session":view["session"],"version":view["version"],**details})
        items=client.get(url+"/suggestions").json()["items"]
        assert not send("review",decision="accept",items=items,token="approval").json()["applied"]
        result=send("candidate-create",id=group["id"],signature=group["signature"],name=group["name"])
        result.raise_for_status()
        assert result.json()["papers"]==[1,2]
        with db.connect(tmp_path) as c:
            assert not c.execute("SELECT 1 FROM research_links").fetchone()
            assert c.execute("SELECT count(*) FROM research_nodes WHERE name='Distinct field'").fetchone()[0]==1
            assert dict(c.execute("SELECT state,count(*) FROM research_items GROUP BY state")) == {"invalid":1,"saved":2}


def test_limited_candidate_coverage_does_not_authorize_major_proposal(tmp_path):
    gateway,calls,_=make(tmp_path,count=1)
    with db.connect(tmp_path) as c:
        c.execute("UPDATE papers SET title='Independent literature topic' WHERE id=1")
        topic=next(n["id"] for n in research.nodes(c).values() if n["level"]==2)
        c.execute("INSERT INTO research_exclusions VALUES(1,?)",(topic,))
    quote=gateway.preview("s",[1],90000,propose=True)
    assert quote["items"][0]["proposal_scope"]=="subtopics"
    assert not calls


def test_readonly_recheck_and_inverse_keep_unselected_links(tmp_path):
    gateway,calls,_=make(tmp_path,count=2)
    with db.connect(tmp_path) as c:
        tree=research.nodes(c)
        core=next(n["id"] for n in tree.values() if n["level"]==1)
        related=next(n["id"] for n in tree.values() if n["level"]==2)
        term=next(n["id"] for n in tree.values() if n["level"]==3)
        before=research.assign(c,tree,1,1,{"rev":0,"links":[{"topic":core,"role":"core"},
            {"topic":related,"role":"related","terms":[term]}]})
        research.assign(c,tree,1,2,{"rev":0,"links":[]})
    assert gateway.preview("s",[1],90000)["requests"]==0
    quote=gateway.preview("s",[1,2],90000,recheck=True)
    assert quote["requests"]==1 and quote["blocked"][0]["paper"]==2
    asyncio.run(gateway.step(gateway.confirm("s",quote["token"])))
    assert len(calls)==1
    with db.connect(tmp_path) as c:
        item=pending(c,1)[0]
        assert item["recheck"] and research.state(c,1)==before
    assert not review(tmp_path,{"version":1,"decision":"accept","items":[item],"token":"no-implicit"})["applied"]
    edited=review(tmp_path,{"version":1,"decision":"remove-related",
        "items":[item|{"topic":related}],"token":"explicit-remove"})
    assert edited["applied"]==[1]
    with db.connect(tmp_path) as c:
        assert research.state(c,1)["links"]==before["links"][:1]
    assert review(tmp_path,{"version":1,"decision":"undo","batch":edited["batch"]})["applied"]==[1]
    with db.connect(tmp_path) as c:
        saved=research.state(c,1)
        assert saved["links"]==before["links"] and saved["excluded"]==before["excluded"]
        assert research.state(c,2)["mode"]=="cleared"
        assert c.execute("SELECT count(*) FROM research_calls").fetchone()[0]==1


def test_021_historical_protocol_is_readonly_and_pending_cost_is_preserved(tmp_path,monkeypatch):
    from test_research_core import old,insert_papers
    from app.research_review import source
    root,_=old(tmp_path,monkeypatch,20)
    insert_papers(root,1)
    with db.connect(root) as c:
        research.publish(c,{},{"rows":[{"path":["领域","主题"]}]})
        topic=next(n["id"] for n in research.nodes(c).values() if n["level"]==1)
        paper,_=source(c,1)
        result={"links":[{"topic":topic,"role":"core","terms":[]}],"basis":"legacy","reason":"legacy","match":0.9}
        c.execute("""INSERT INTO research_suggestions(paper,fingerprint,signature,version,rev,epoch,status,origin,result)
            VALUES(1,'fixture-old-fingerprint','legacy',1,?,?,'pending','model',?)""",
            (paper["rev"],paper["epoch"],json.dumps(result)))
        c.execute("""INSERT INTO research_runs(id,kind,status,total,binding,version)
                     VALUES(1,'classify','running',1,'fixture',1)""")
        c.execute("INSERT INTO research_calls(id,fingerprint,run,state,reserve) VALUES('call','request',1,'sending',20000)")
        c.execute("INSERT INTO research_items(run,paper,fingerprint,state,call) VALUES(1,1,'item','sending','call')")
    with TestClient(create_app(Settings(root,doi_enabled=False))) as client:
        item=client.get("/api/v1/papers/1/workspace-detail").json()
        assert not item["suggestions"]
        history,=item["suggestion_history"]
        assert history["status"]=="stale" and not {"basis","reason","match"} & history.keys()
        with db.connect(root) as c:
            assert c.execute("PRAGMA user_version").fetchone()[0]==31
            assert tuple(c.execute("SELECT state,reserve FROM research_calls").fetchone())==("unknown",20000)
            assert c.execute("SELECT state FROM research_items").fetchone()[0]=="unknown"
            assert not c.execute("SELECT 1 FROM research_links").fetchone()
