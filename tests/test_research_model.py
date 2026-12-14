import asyncio,json,time,sqlite3
from dataclasses import replace
import httpx
import pytest
from app import db,research
from app.config import Settings
from app.model_client import ModelClient
from app.model_connections import ModelBinding
from app.research_meter import Ledger,Rate
from app.research_model import Gateway,RequestError
from test_workspace import insert_papers


class Catalog:
    binding=ModelBinding(connection_id="mock",version=1,model="v1")
    ready=True

    def role_choices(self):
        return {"primary":self.binding}

    def resolve(self,binding,settings):
        from app.model_client import ModelError
        if not self.ready:
            raise ModelError("MODEL_REBIND_REQUIRED")
        return replace(settings,model_name=binding.model)


def make(root,limit=900000,ledger=None,count=5,*,domain=True):
    db.initialize(root)
    insert_papers(root,count)
    with db.connect(root) as c:
        if domain:
            research.publish(c,{},dict(rows=[dict(path=["测试","Paper"]),dict(path=["测试","Paper","二级","恢复"])]))
        c.execute("UPDATE papers SET author_keywords_json='[\"example\"]'")
    if not ledger:
        ledger=Ledger(root/"ledger.db")
        ledger.provision()
    calls=[]
    flags=[]
    rates={("mock",1,"v1"):Rate("test","CNY",20000,limit,100,int(time.time())+600,1024,20000)}
    def respond(request):
        body=json.loads(request.content)
        items=json.loads(body["messages"][1]["content"])["items"]
        calls.append(items)
        assert body["model"]=="v1"
        if "timeout" in flags:
            raise httpx.ReadTimeout("fixture")
        for hook in flags:
            if callable(hook):
                hook()
        answers=[dict(id=i["id"],core=i["candidates"][0]["id"],status="matched",terms=[],related=[],alternatives=[],proposals=[]) for i in items]
        if "bad" in flags:
            term=next(n["id"] for n in items[0]["candidates"] if n["level"]==3)
            answers[0]["terms"]=[{"id":term,"parent":answers[0]["core"]}]
        if "low" in flags:
            answers[0].update(core=None,status="insufficient")
        if "ambiguous" in flags:
            answers[0].update(core=None,status="ambiguous",alternatives=[n["id"] for n in items[0]["candidates"] if n["level"] in (1,2)])
        content=json.dumps(dict(items=answers))
        truncated="truncate" in flags
        return httpx.Response(200,json={"choices":[{"finish_reason":"length" if truncated else "stop",
                "message":{"content":content[:-55] if truncated else content}}],"usage":{"prompt_tokens":50,"completion_tokens":25,"total_tokens":75}})
    settings=Settings(root,model_base_url="https://mock.invalid",model_api_key="mock-only",model_name="v1")
    return Gateway(root,Catalog(),settings,ModelClient(settings,httpx.MockTransport(respond)),ledger,rates),calls,flags


def run(gateway,ids,group=1):
    quote=gateway.preview("session",ids,900000,group=group)
    job=gateway.confirm("session",quote["token"])
    assert gateway.confirm("session",quote["token"])==job
    asyncio.run(gateway.step(job))
    return job


@pytest.mark.parametrize("mode,expected",[("success","saved"),("timeout","unknown"),("bad","invalid"),("low","saved"),("clear","stale"),("rules","stale")])
def test_one(tmp_path,mode,expected):
    g,calls,flags=make(tmp_path)
    flags.append(mode)
    def change():
        with db.connect(tmp_path) as c:
            if mode=="clear":
                research.assign(c,research.nodes(c),1,1,{"links":[],"rev":0})
            if mode=="rules":
                research.publish(c,research.nodes(c),dict(rows=[dict(path=["B"])]))
    flags.append(change)
    job=run(g,[1])
    g.recover()
    asyncio.run(g.step(job))
    assert len(calls)==1
    assert set(calls[0][0])=={"title","author_keywords","id","candidates"}
    with db.connect(tmp_path) as c:
        assert c.execute("SELECT state FROM research_items").fetchone()[0]==expected
        assert not c.execute("SELECT 1 FROM research_links").fetchone()
        if mode=="low":
            assert c.execute("SELECT status FROM research_suggestions").fetchone()[0]=="insufficient"
        assert c.execute("SELECT count(*) FROM research_calls").fetchone()[0]==1
    if mode!="rules":
        assert g.preview("session",[1],900000)["requests"]==0


def test_partial(tmp_path):
    g,calls,flags=make(tmp_path)
    flags.append("truncate")
    run(g,[1,2,3,4],4)
    flags.clear()
    run(g,[1,2,3,4])
    assert [len(x) for x in calls]==[4,1]
    assert calls[1][0]["title"]==calls[0][3]["title"]
    with db.connect(tmp_path) as c:
        assert c.execute("SELECT count(*) FROM research_cache").fetchone()[0]==4


def test_two_libraries(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    first,a,_=make(tmp_path/"a",30000)
    second,b,_=make(tmp_path/"b",30000,first.ledger)
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda g:run(g,[1]),[first,second]))
    assert len(a)+len(b)==1
    with pytest.raises(RequestError):
        first.preview("s",[2,3],20000)


def test_revoke_and_pause(tmp_path):
    g,calls,flags=make(tmp_path)
    token=g.preview("session",[1,2,3],90000)["token"]
    job=g.confirm("session",token)
    g.control(job,"pause")
    asyncio.run(g.step(job))
    assert not calls
    g.control(job,"resume")
    flags.append(lambda:g.control(job,"revoke"))
    asyncio.run(g.step(job))
    asyncio.run(g.step(job))
    assert len(calls)==1
    with db.connect(tmp_path) as c:
        assert not c.execute("SELECT 1 FROM research_cache").fetchone()


def test_binding_and_quote(tmp_path):
    g,calls,_=make(tmp_path)
    quote=g.preview("session",[1],90000)
    assert int(time.time())<quote["expires_at"]<=int(time.time())+600
    token=quote["token"]
    expired=g.preview("session",[1],90000)["token"]
    with db.connect(tmp_path) as c:
        c.execute("UPDATE research_quotes SET expires=0 WHERE id=?",(expired,))
    with pytest.raises(RequestError,match="报价已过期"):
        g.confirm("session",expired)
    key=("mock",1,"v1")
    rate=g.rates[key]
    g.catalog.binding=ModelBinding(connection_id="another",version=3,model="v2")
    with pytest.raises(RequestError,match="主模型连接或思考强度已变化"):
        g.confirm("session",token)
    g.catalog.binding=ModelBinding(connection_id="mock",version=1,model="v1")
    g.rates[key]=replace(rate,revision="new")
    with pytest.raises(RequestError,match="费率已变化"):
        g.confirm("session",token)
    g.rates[key]=replace(rate,maximum=0)
    with pytest.raises(RequestError):
        g.preview("session",[1],90000)
    g.rates[key]=rate
    job=g.confirm("session",token)
    g.catalog.ready=False
    asyncio.run(g.step(job))
    assert not calls
    g.catalog.ready=True
    g.catalog.binding=ModelBinding(connection_id="new",version=2,model="v2")
    g.control(job,"resume")
    asyncio.run(g.step(job))
    assert len(calls)==1
    g.ledger.identity=None
    with pytest.raises(RequestError):
        g.preview("session",[2],90000)


def test_auto_import(tmp_path):
    from app.research_review import tick
    g,calls,flags=make(tmp_path,count=17)
    token=g.preview("s",[1],900000)["token"]
    grant=g.grant("s",token,30)
    with db.connect(tmp_path) as c:
        c.executemany("INSERT INTO research_queue(paper,auto_token) VALUES(?,?)",[(i,grant) for i in range(1,18)])
    tick(tmp_path,g)
    tick(tmp_path,g)
    for _ in range(18):
        asyncio.run(g.step(1))
    assert len(calls)==17
    assert len({c[0]["title"] for c in calls})==17
    with db.connect(tmp_path) as c:
        assert not c.execute("SELECT 1 FROM research_queue WHERE auto_token IS NOT NULL").fetchone()
        c.execute("UPDATE papers SET archived_at=CURRENT_TIMESTAMP WHERE id=1")
        c.execute("UPDATE papers SET archived_at=NULL,title='Revised Paper' WHERE id=1")
        c.execute("UPDATE research_queue SET pending=1 WHERE paper=1")
    tick(tmp_path,g)
    with db.connect(tmp_path) as c:
        assert c.execute("SELECT count(*) FROM research_runs WHERE kind='classify'").fetchone()[0]==1
    assert not g.automatic([2],grant)
    with db.connect(tmp_path) as c:
        assert not c.execute("SELECT 1 FROM research_links").fetchone()
        assert c.execute("SELECT count(*) FROM research_suggestions WHERE origin='model' AND status='pending'").fetchone()[0]==16
    g.revoke_grant()
    assert not g.automatic([2],grant)


def test_doi_and_privacy(tmp_path):
    g,calls,_=make(tmp_path)
    with db.connect(tmp_path) as c:
        c.execute("UPDATE papers SET doi_key='10.5555/mock',doi_state='pending' WHERE id=1")
        c.execute("UPDATE papers SET original_name='PRIVATE.pdf' WHERE id=2")
        c.execute("UPDATE research_state SET metadata=? WHERE paper=2",(json.dumps({"abstract":"Approved long-title abstract"}),))
        c.execute("UPDATE papers SET title=NULL WHERE id=3")
        c.execute("UPDATE research_state SET metadata=? WHERE paper=3",(json.dumps({"abstract":"Approved"}),))
    quote=g.preview("s",[1,2,3],90000,abstract=True)
    assert len(quote["items"])==2 and "PRIVATE" not in json.dumps(quote["items"])
    assert quote["items"][0]["abstract"]=="Approved long-title abstract"
    assert quote["items"][1]["abstract"]=="Approved"
    assert quote["blocked"][0]["paper"]==1
    assert not calls

def test_authorized_filter(tmp_path):
    from app.agent_tasks import FilterIntent,FILTER_PROMPT
    g,calls,_=make(tmp_path)
    def respond(request):
        source=json.loads(json.loads(request.content)["messages"][1]["content"])
        assert source==dict(instruction="标题包含 Paper")
        calls.append(1)
        return httpx.Response(200,json={"choices":[{"finish_reason":"stop","message":{"content":json.dumps(dict(
            title="Paper",author=None,category=None,tags=[],unsupported=False))}}]})
    g.client=ModelClient(g.settings,httpx.MockTransport(respond))
    q=g.task_quote("s","filter",dict(instruction="标题包含 Paper"),20000)
    assert not calls and q["requests"]==1
    result=asyncio.run(g.task_send("s",q["token"],"filter",FILTER_PROMPT,FilterIntent,lambda x,fields:x.model_dump()))
    assert result["title"]=="Paper" and len(calls)==1
    assert g.task_quote("s","filter",dict(instruction="标题包含 Paper"),20000)["reused"]
    assert len(calls)==1


@pytest.mark.parametrize("case",["single","batch","skip","keep_separate","offline"])
def test_import_pipeline(tmp_path,monkeypatch,case):
    from app import imports,citations,crossref
    from app.pdf.document import parse
    from test_tex_tasks import paper_content
    from app.research_review import tick
    from starlette.datastructures import UploadFile
    from io import BytesIO
    g,calls,_=make(tmp_path,count=1)
    auto=case!="offline"
    if auto:
        token=g.preview("s",[1],900000)["token"]
        g.grant("s",token,30)
    late=case in ("skip","keep_separate")
    raw=paper_content()
    source=tmp_path/"fixture.pdf"
    source.write_bytes(raw)
    parsed=parse(source)
    doi="10.5555/fixture"
    parsed.update(title="Paper title",author_keywords=["example"],raw_doi=doi if late else None,references=[])
    def parser(_,src,dst,*args,**kwargs):
        dst.write_text(json.dumps({"data":parsed}),encoding="utf8")
    monkeypatch.setattr(imports,"run_pdf",parser)
    if late:
        with db.connect(tmp_path) as c:
            c.execute("UPDATE papers SET verified_doi=?,doi_state='verified',doi_metadata_json='{}' WHERE id=1",(doi,))
            c.execute("DELETE FROM research_queue")
    worker=imports.ImportWorker(g.settings)
    files=list(range(17))+[0,1,2] if case=="batch" else [0]
    def upload(key):
        return imports.accept_upload(tmp_path,[UploadFile(BytesIO(raw+str(i).encode()),filename="synthetic.pdf") for i in files],
                                     10**7,key,int(late),auto)
    assert upload("one")==upload("one")
    if case=="batch":
        from app.main import create_app
        from fastapi.testclient import TestClient
        client=TestClient(create_app(g.settings))
        overflow=client.post("/api/v1/import-batches",files=[("files",("synthetic.pdf",raw,"application/pdf"))]*21,
                             data={"classify":"yes"},headers={"Idempotency-Key":"overflow"})
        client.close()
        assert overflow.status_code==422 and overflow.json()["error"]["code"]=="BATCH_FILE_COUNT"
        with db.connect(tmp_path) as c:
            assert c.execute("SELECT count(*) FROM import_batches").fetchone()[0]==1
            assert c.execute("SELECT count(*) FROM import_files").fetchone()[0]==20
    while row:=worker.claim():
        worker.process(row)
    tick(tmp_path,g)
    if case=="single":
        upload("two")
        worker.process(worker.claim())
        tick(tmp_path,g)
    searches=[]
    if late:
        assert not calls and not g.preview("s",[2],900000)["requests"]
        verifier=citations.CitationWorker(g.settings,httpx.MockTransport(lambda req:httpx.Response(500)))
        async def verified(entry):
            searches.append(entry)
            return crossref.Result("verified",doi,"crossref_direct",{})
        verifier.client.verify=verified
        asyncio.run(verifier.run(verifier.claim()))
        tick(tmp_path,g)
        assert not g.preview("s",[2],900000)["requests"]
        citations.duplicate_decision(tmp_path,1,case,True,imports.enqueue_review)
        tick(tmp_path,g)
        assert len(searches)==1
    with db.connect(tmp_path) as c:
        runs=[r[0] for r in c.execute("SELECT id FROM research_runs")]
    for job in runs:
        for _ in range(18):
            asyncio.run(g.step(job))
    assert len(calls)=={"single":1,"batch":17,"skip":0,"keep_separate":1,"offline":0}[case]
    with db.connect(tmp_path) as c:
        assert not c.execute("SELECT 1 FROM jobs WHERE type IN ('organize_paper','reading_notes')").fetchone()
        assert c.execute("SELECT count(*) FROM research_cache").fetchone()[0]==len(calls)
        assert not c.execute("SELECT 1 FROM research_links").fetchone()
    if case=="single":
        # The same content is still a cache hit after a restart, including the recheck entry point.
        for existing in (False,True):
            g.recover()
            preview=g.preview("new-session",[2],90000,recheck=existing)
            assert preview["reuse"]==[2] and preview["requests"]==0
        with db.connect(tmp_path) as c:
            assert c.execute("SELECT count(*) FROM papers").fetchone()[0]==2  # one pre-existing fixture and one import
            assert c.execute("SELECT count(*) FROM research_suggestions WHERE paper=2 AND origin='model' AND status='pending'").fetchone()[0]==1
            assert c.execute("SELECT count(*) FROM research_calls").fetchone()[0]==1


def test_ambiguous_and_cross_parent_are_review_and_error_respectively(tmp_path):
    g,calls,flags=make(tmp_path,count=2)
    flags.append("ambiguous")
    run(g,[1])
    flags[:]=["bad"]
    run(g,[2])
    assert len(calls)==2
    with db.connect(tmp_path) as c:
        assert [tuple(item) for item in c.execute("SELECT paper,state FROM research_items ORDER BY paper")]==[(1,"saved"),(2,"invalid")]
        row,=c.execute("SELECT status,result FROM research_suggestions WHERE origin='model'")
        assert row["status"]=="conflict"
        result=json.loads(row["result"])
        assert result["classification"]=="ambiguous" and len(result["alternatives"])==2
        assert not {"reason","basis","match"} & result.keys()
        assert c.execute("SELECT error FROM research_runs WHERE id=2").fetchone()[0]=="模型返回未通过分类校验"
        assert not c.execute("SELECT 1 FROM research_links").fetchone()
        assert c.execute("SELECT max(id) FROM research_versions").fetchone()[0]==1


@pytest.mark.parametrize("condition",["domain","binding","cancelled"])
def test_startup_without_domain_binding_or_consent_stays_local(tmp_path,condition):
    from app.research_review import tick
    g,calls,_=make(tmp_path,count=1,domain=condition!="domain")
    if condition=="binding":
        g.catalog.binding=None
        with pytest.raises(RequestError):
            g.preview("session",[1],20000)
    else:
        quote=g.preview("session",[1],20000)
        assert quote["requests"]==int(condition=="cancelled")
    with db.connect(tmp_path) as c:
        c.execute("INSERT OR REPLACE INTO research_queue(paper,pending,auto_token) VALUES(1,1,NULL)")
    g.recover()
    tick(tmp_path,g)
    with db.connect(tmp_path) as c:
        assert c.execute("SELECT title FROM papers WHERE id=1").fetchone()[0]
        assert not c.execute("SELECT 1 FROM research_calls").fetchone()
        assert not c.execute("SELECT 1 FROM research_links").fetchone()
    assert not calls


@pytest.mark.parametrize("edit",["assign","term","tag"])
def test_late_response_cannot_restore_removed_term_or_override_manual_edit(tmp_path,edit):
    from app import organization
    g,calls,flags=make(tmp_path,count=1)
    with db.connect(tmp_path) as c:
        tree=research.nodes(c)
        topic,term=[next(key for key,node in tree.items() if node["level"]==level) for level in (2,3)]
        links=[{"topic":topic,"role":"core","terms":[term]}]
        if edit=="term":
            research.assign(c,tree,1,1,{"rev":0,"links":links})
        if edit=="tag":
            organization.replace_tags(c,1,["原标签"],"user")
            c.execute("UPDATE papers SET tags_confirmed=1 WHERE id=1")

    def change():
        if edit=="tag":
            organization.update_organization(tmp_path,1,organization.OrganizationEdit(expected_version=0,tags=[]))
            return
        with db.connect(tmp_path) as c:
            research.assign(c,tree,1,1,{"rev":int(edit=="term"),"links":[{"topic":topic,"role":"core","terms":[]}]})

    flags.append(change)
    token=g.preview("s",[1],20000,recheck=edit=="term")["token"]
    job=g.confirm("s",token)
    asyncio.run(g.step(job))
    asyncio.run(g.step(job))
    assert len(calls)==1
    with db.connect(tmp_path) as c:
        assert c.execute("SELECT state FROM research_items").fetchone()[0]=="stale"
        assert c.execute("SELECT count(*) FROM research_calls").fetchone()[0]==1
        assert not c.execute("SELECT 1 FROM research_terms").fetchone()
        assert not c.execute("SELECT 1 FROM paper_tags").fetchone()
        state=research.state(c,1,tree)
        assert bool(state["links"])==(edit!="tag")
        assert state["excluded"]==([term] if edit=="term" else [])


def test_missing_abstract_and_manual_metadata(tmp_path):
    g,calls,_=make(tmp_path)
    with db.connect(tmp_path) as c:
        c.execute("UPDATE papers SET title=NULL,author_keywords_json='[]' WHERE id IN (1,2)")
        c.execute("UPDATE research_state SET metadata=? WHERE paper=1",(json.dumps(dict(abstract="Paper abstract")),))
    quote=g.preview("s",[1,2],90000,abstract=True)
    assert quote["requests"]==1 and quote["blocked"][0]["paper"]==2
    asyncio.run(g.step(g.confirm("s",quote["token"])))
    with db.connect(tmp_path) as c:
        c.execute("UPDATE research_state SET metadata=?,rev=rev+1 WHERE paper=2",(json.dumps(dict(title="Paper revised")),))
    run(g,[2])
    assert len(calls)==2 and calls[0][0]["abstract"]=="Paper abstract" and "abstract" not in calls[1][0]


def test_unknown_across_restore(tmp_path):
    from app import desktop_backup
    g,calls,flags=make(tmp_path/"a",30000)
    flags.append("timeout")
    run(g,[1])
    g.recover()
    with sqlite3.connect(g.ledger.path) as c:
        c.execute("UPDATE holds SET month='2020-01'")
    h,other,_=make(tmp_path/"b",30000,g.ledger)
    run(h,[1])
    desktop_backup.create(tmp_path/"a",tmp_path/"backup.zip")
    desktop_backup.restore(tmp_path/"backup.zip",tmp_path,"copy")
    restored=tmp_path/"copy"
    with db.connect(restored) as c:
        assert c.execute("SELECT state,reserve FROM research_calls").fetchone()[:]==("unknown",20000)
        assert not c.execute("SELECT 1 FROM research_quotes WHERE revoked=0").fetchone()
    copy=Gateway(restored,g.catalog,replace(g.settings,data_dir=restored),g.client,g.ledger,g.rates)
    copy.recover()
    ledger=copy.billing_view()["ledger"]
    call,=ledger["calls"]
    assert call["local_state"]=="unknown" and not call["local_instance"]
    assert ledger["totals"]==[{"currency":"CNY","state":"unknown","requests":1,"amount":20000}]
    assert not copy.preview("restored",[1],90000)["requests"]
    with pytest.raises(RequestError):
        copy.reconcile(call["id"],10000,"合成账单")
    assert g.billing_view()["ledger"]["totals"]==ledger["totals"]
    assert len(calls)==1 and not other

