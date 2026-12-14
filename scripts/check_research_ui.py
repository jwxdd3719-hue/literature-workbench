"""Synthetic PDF and a deterministic local transport for desktop tests only."""
import os,sys,json,time,threading,shutil,socket,traceback
from pathlib import Path
os.environ["MODEL_API_KEY"]=""
scale=os.getenv("QA_WEBVIEW_SCALE")
phase2=os.getenv("QA_PHASE2_FOLLOWUP")=="1"
stage2_gate=os.getenv("QA_STAGE2_GATE")=="1"
stage2_filter=os.getenv("QA_STAGE2_FILTER")=="1"
stage2_import=os.getenv("QA_STAGE2_IMPORT")=="1"
stage2_runs=os.getenv("QA_STAGE2_RUNS")=="1"
stage2_wire=os.getenv("QA_STAGE2_WIRE")=="1"
stage2_doi=os.getenv("QA_STAGE2_DOI")=="1"
stage2_guard=os.getenv("QA_STAGE2_GUARD","")
stage2_restore=os.getenv("QA_STAGE2_RESTORE")=="1"
stage2_manual=os.getenv("QA_STAGE2_MANUAL")=="1"
stage3_reference=os.getenv("QA_STAGE3_REFERENCE","")
stage4_personal=os.getenv("QA_STAGE4_PERSONAL")=="1"
stage4_history=os.getenv("QA_STAGE4_HISTORY")=="1"
stage4_terms=os.getenv("QA_STAGE4_TERMS")=="1"
stage4_filters=os.getenv("QA_STAGE4_FILTERS")=="1"
stage4_exports=os.getenv("QA_STAGE4_EXPORTS")=="1"
stage4_workspace=os.getenv("QA_STAGE4_WORKSPACE")=="1"
stage4_mixed=os.getenv("QA_STAGE4_MIXED")=="1"
stage4_legacy=os.getenv("QA_STAGE4_LEGACY")=="1"
stage4_positions=os.getenv("QA_STAGE4_POSITIONS")=="1"
historical_fixture=stage4_mixed or stage4_legacy
assert stage3_reference in ("","valid","invalid","sources","empty")
assert stage2_guard in ("","domain","binding","consent")
metered=any((phase2,stage2_gate,stage2_filter,stage2_import,stage2_runs,stage2_wire,stage2_doi,stage2_guard,stage2_restore,stage2_manual,stage3_reference))
if scale in ("1.25","2"):
    os.environ["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"]="--force-device-scale-factor="+scale
import webview,uvicorn,secrets

sys.path.insert(0,str(Path(__file__).resolve().parent.parent))
from app.desktop_server import desktop_app
base=Path(__file__).resolve().parent.parent/"tmp"
restart=len(sys.argv)>1
tag=sys.argv[1] if restart else secrets.token_hex(3)
assert len(tag)==6 and all(x in "0123456789abcdef" for x in tag)
base=base/("synthetic-"+tag)
path=base/"profile"
path.mkdir(exist_ok=True,parents=True)
root=base/"library"

import hashlib,httpx
from app import desktop_server,db
from app.pdf.document import parse
from app.imports import persist
from app.config import Settings
from app.model_connections import ModelConnections
sys.path.insert(0,str(base.parent.parent/"tests"))
from test_tex_tasks import paper_content,translated,model_reply
if historical_fixture and not restart:
    original=db.ROOT
    db.ROOT=base/"fixture-code"
    migrations=db.ROOT/"migrations"
    migrations.mkdir(parents=True)
    for script in (original/"migrations").glob("*.sql"):
        if int(script.name[:3])<=18:
            shutil.copyfile(script,migrations/script.name)
    try:
        db.initialize(root)
    finally:
        db.ROOT=original
else:
    db.initialize(root)
if not restart:
    source=root/"pdfs/1.pdf"
    data=paper_content()
    if stage4_positions:
        import fitz
        with fitz.open(stream=data,filetype="pdf") as pdf:
            pdf.new_page().insert_text((65,90),"Synthetic original page two")
            data=pdf.tobytes()
    source.write_bytes(data)
    with db.connect(root) as con:
        pid=persist(con,dict(original_name="synthetic.pdf",sha256=hashlib.sha256(data).hexdigest(),byte_size=len(data),id=-1),parse(source))
        con.execute("update papers set storage_state='ready' where id=?",(pid,))
        from app import research
        if stage2_guard!="domain":
            research.publish(con,{},{"rows":[{"path":p} for p in [["供应链管理","供应链网络","网络稳定性","冲击传播与长周期恢复 LongTermRecoveryAcrossInternationalSupplyNetworks"],["供应链管理","供应链网络","网络稳定性","恢复"],["运营管理","管理研究","供应链韧性","恢复"]]]})
        tree=research.nodes(con)
        links=[dict(topic=k,terms=[i for i,t in tree.items() if t["parent"]==k],role="core" if v["name"]=="网络稳定性" else "related") for k,v in tree.items() if v["level"]==2]
        if tree:
            research.assign(con,tree,1,pid,dict(rev=0,links=links))
        for i in range(2,11):
            extra=data+b"\n% sample "+str(i).encode()
            (root/f"pdfs/{i}.pdf").write_bytes(extra)
            ident=persist(con,dict(original_name=f"synthetic-{i}.pdf",sha256=hashlib.sha256(extra).hexdigest(),byte_size=len(extra),id=-1),parse(source))
            con.execute("UPDATE papers SET storage_state='ready',title=? WHERE id=?",(f"合成论文 {i} · 供应链韧性",ident))
        from app.research_review import analyze
        if tree and not historical_fixture:
            analyze(con,list(range(2,11)),tree,1)
            con.execute("INSERT INTO research_runs(kind,status,total,done,binding,version) VALUES('local','succeeded',9,9,'本地规则 · 无费用',1)")
        if historical_fixture:
            previous=research.state(con,2,tree)
            research.assign(con,tree,1,2,dict(rev=0,links=links))
            con.execute("UPDATE research_state SET automatic=1 WHERE paper=2")
            con.execute("INSERT INTO research_examples(paper,rev,version) VALUES(2,1,1)")
            con.execute("UPDATE papers SET year=2024 WHERE id=2")
            con.execute("""INSERT INTO research_suggestions(paper,fingerprint,signature,version,rev,epoch,status,origin,result)
                SELECT 3,'old-ai','old-ai',1,rev,epoch,'pending','model','{"links":[]}' FROM research_state WHERE paper=3""")
            if stage4_legacy:
                batch=con.execute("INSERT INTO research_reviews(action) VALUES('auto')").lastrowid
                con.execute("""INSERT INTO research_decisions(batch,paper,before_json,after_json,action)
                    VALUES(?,2,?,?,'auto')""",(batch,db.dump([previous,"pending"]),db.dump(research.state(con,2,tree))))
                con.execute("INSERT INTO research_runs(id,kind,status,total,binding,version) VALUES(1,'classify','running',1,'fixture',1)")
                con.execute("INSERT INTO research_calls(id,fingerprint,run,state,reserve) VALUES('legacy-call','synthetic',1,'sending',20000)")
                con.execute("INSERT INTO research_items(run,paper,fingerprint,state,call) VALUES(1,2,'synthetic','sending','legacy-call')")
                con.execute("INSERT OR REPLACE INTO research_queue(paper,pending,auto_token) VALUES(2,1,'retired')")
        version="a"*32
        folder=root/"tex-artifacts"/"1"/version
        folder.mkdir(parents=True)
        import fitz
        with fitz.open() as pdf:
            pdf.new_page().insert_text((60,90),"本地已有译文 · 合成测试",fontname="china-s",fontsize=18)
            if stage4_positions:
                for page in (2,3):
                    pdf.new_page().insert_text((60,90),"本地已有译文 · "+str(page),fontname="china-s",fontsize=18)
            pdf.save(folder/"translation.pdf")
        con.execute("""INSERT INTO tex_tasks(paper_id,source_sha256,plan_json,published_version) VALUES(?,?,?,?)""",
                    (1,hashlib.sha256(data).hexdigest(),'{"items":[]}',version))
if stage4_legacy:
    from app import desktop_backup
    archive=base/"synthetic-018.zip"
    desktop_backup.create(root,archive)
    desktop_backup.restore(archive,base,"legacy-restored")
    root=base/"legacy-restored"
    db.initialize(root)
elif stage4_mixed and not restart:
    from app import research, research_review
    db.initialize(root)
    with db.connect(root) as con:
        tree=research.nodes(con)
        topic=next(key for key,n in tree.items() if n["name"]=="网络稳定性")
        for pid in (4,5,6):
            paper,_=research_review.source(con,pid)
            research_review.record(con,paper,"synthetic-review-"+str(pid),
                {"links":[{"topic":topic,"role":"core","terms":[]}]},"local",1)
        con.execute("UPDATE research_queue SET pending=0")
        queue={item["paper"]:item for item in research_review.pending(con)}
    for pid,decision in ((4,"accept"),(5,"reject")):
        result=research_review.review(root,dict(version=1,items=[queue[pid]],decision=decision,token="mixed-"+str(pid)))
        assert result["applied"]==[pid]
invocations=[]
searches=[]
bad=[]
gateways=[]
discoveries=[]
wire_models=[]
release_reply=threading.Event()
def respond(request):
    body=json.loads(json.loads(request.content)["messages"][1]["content"])
    if stage3_reference:
        assert set(body)=={"topic","records"} and body["topic"]=="synthetic review"
        assert len(body["records"])==1 and set(body["records"][0])=={"title","abstract","keywords"}
        assert "PRIVATE_" not in json.dumps(body)
        invocations.append(body)
        rows=[{"path":["参考用合成领域"],"definition":"模拟定义"},{"path":["参考用合成领域","跨域恢复"]},
              {"path":["参考用合成领域","跨域恢复","多主体协调"]}]
        reply={"rows":rows}
        if stage3_reference=="invalid":
            reply["representative"]=["https://never-follow.invalid/private"]
        return httpx.Response(200,json={"choices":[{"finish_reason":"stop","message":{"content":json.dumps(reply)}}]})
    if stage2_import or stage2_doi:
        assert set(body)=={"items"} and len(body["items"])==1
        item=body["items"][0]
        assert set(item)=={"id","title","author_keywords","candidates"}
        invocations.append(item)
        core=next(n["id"] for n in item["candidates"] if n["level"] in (1,2))
        answer={"id":item["id"],"status":"matched","core":core,"related":[],"terms":[],"alternatives":[],"proposals":[]}
        return httpx.Response(200,json={"choices":[{"finish_reason":"stop","message":{"content":json.dumps({"items":[answer]})}}]})
    if stage2_filter:
        assert body=={"instruction":"研究同名"}
        invocations.append(body)
        answer={"title":None,"author":"Example","category":None,"tags":[],"unsupported":False}
        return httpx.Response(200,json={"choices":[{"finish_reason":"stop","message":{"content":json.dumps(answer)}}]})
    if stage2_gate or stage2_restore:
        assert set(body)=={"items"} and len(body["items"])==1
        item=body["items"][0]
        invocations.append(item)
        assert item["title"].startswith("待核账")
        raise httpx.ReadTimeout("synthetic timeout")
    if phase2:
        assert set(body)=={"items"} and len(body["items"])==1
        item=body["items"][0]
        assert set(item)=={"id","title","author_keywords","candidates","proposal_scope"}
        assert "PRIVATE_" not in json.dumps(item)
        assert all(set(candidate)=={"id","level","parent","domain","name"} for candidate in item["candidates"])
        invocations.append(item)
        domain=next(candidate["id"] for candidate in item["candidates"] if candidate["level"]==0)
        answer={"id":item["id"],"status":"no_fit","core":None,"related":[],"terms":[],"alternatives":[],
                "proposals":[{"level":1,"parent":domain,"name":"公共空间研究"}]}
        return httpx.Response(200,json={"choices":[{"finish_reason":"stop","message":{
            "content":json.dumps({"items":[answer]})}}]})
    invocations.append("attempt")
    parts=body["segments"]
    invocations.append(len(parts))
    if "tex" in parts[0]:
        return model_reply([dict(id=s['id'],issues=[]) for s in parts])
    if bad:
        return model_reply([])
    return model_reply([translated(s) for s in parts])


async def script_runs(request):
    import asyncio

    message=json.loads(request.content)
    wire_models.append(message["model"])
    wire=json.loads(message["messages"][1]["content"])
    assert set(wire)=={"items"}
    items=wire["items"]
    invocations.append(items if stage2_wire else [item["title"] for item in items])
    follow_up=items[0]["title"].startswith(("停止组","人工清空组","旧版本组","人工改动组"))
    if follow_up:
        assert await asyncio.to_thread(release_reply.wait,35)
    answers=[]
    for item in items:
        choices=[candidate["id"] for candidate in item["candidates"] if candidate["level"] in (1,2)]
        answer={"id":item["id"],"status":"matched","core":choices[0],"related":[],"terms":[],"alternatives":[],"proposals":[]}
        if stage2_wire and item["title"].startswith("歧义组"):
            answer.update(status="ambiguous",core=None,alternatives=choices[:2])
        if stage2_wire and item["title"].startswith("错父组"):
            term=next(candidate["id"] for candidate in item["candidates"] if candidate["level"]==3)
            answer["terms"]=[{"id":term,"parent":choices[0]}]
        answers.append(answer)
    raw=json.dumps({"items":answers})
    cut=len(items)==4
    return httpx.Response(200,json={"choices":[{"finish_reason":"length" if cut else "stop",
        "message":{"content":raw[:-55] if cut else raw}}]})


async def doi_reply(request):
    import asyncio

    assert request.url.host=="api.crossref.org" and request.url.path.startswith("/works/10.5555/qa-")
    number=int(request.url.path.rsplit("-",1)[1])
    searches.append(number)
    assert await asyncio.to_thread(release_reply.wait,20)
    return httpx.Response(200,json={"message":{"DOI":f"10.5555/qa-{number}","title":[f"Synthetic duplicate {number}"],
        "author":[{"family":"Scholar"}],"issued":{"date-parts":[[2024]]},"container-title":["Synthetic Journal"]}})


if stage2_doi:
    from app import imports
    def parse_doi(operation,source,destination,*args,**kwargs):
        assert operation=="parse"
        number=int(source.read_bytes().rsplit(b"% synthetic native test ",1)[1])
        payload=parse(source)
        payload.update(title=f"Synthetic duplicate {number}",raw_doi=f"10.5555/qa-{number}",authors=["Example Scholar"],
                       year=2024,venue="Synthetic Journal",author_keywords=["fixture"],references=[])
        destination.write_text(json.dumps({"data":payload}),encoding="utf-8")
    imports.run_pdf=parse_doi


real=desktop_server.create_app
def isolated(settings,desktop,model_connections):
    from dataclasses import replace
    transport=httpx.MockTransport(script_runs if stage2_runs or stage2_wire or stage2_manual else respond)
    app=real(replace(settings,doi_enabled=stage2_doi,crossref_mailto=""),desktop=True,model_connections=model_connections,
             model_transport=transport,crossref_transport=httpx.MockTransport(doi_reply) if stage2_doi else None)
    def public_fixture(req):
        if stage3_reference and req.url.host=="api.openalex.org":
            assert req.url.path=="/works" and req.url.params["search"]=="synthetic review"
            searches.append("openalex")
            if stage3_reference=="sources":
                shared={"title":"合成综述 · 网络复原与稳定性","doi":"https://doi.org/10.5555/qa-reference",
                        "publication_year":2025,"language":"en","keywords":[{"display_name":"模拟跨源"}]}
                return httpx.Response(200,json={"results":[shared|{"type":"article"},shared|{"type":"preprint"}]})
            return httpx.Response(429,headers={"Retry-After":"120"})
        assert req.url.host=="api.crossref.org" and req.url.params["query.bibliographic"]=="synthetic review"
        searches.append(1)
        rows=[] if stage3_reference=="empty" else [{"title":["合成综述 · 网络稳定性与恢复"],"type":"journal-article","DOI":"10.5555/qa-reference",
            "author":[{"family":"PRIVATE_AUTHOR"}],"published":{"date-parts":[[2025]]},"container-title":["PRIVATE_VENUE"],
            "language":"en","abstract":"<p>合成题录摘要</p><script>PRIVATE_UNTRUSTED</script>","keywords":["合成"]}]
        return httpx.Response(200,json={"message":{"items":rows}})
    app.state.discovery.transport=httpx.MockTransport(public_fixture)
    if stage3_reference:
        discoveries.append(app.state.discovery)
    if metered:
        from contextlib import asynccontextmanager
        from app.research_meter import Ledger,Rate
        lifespan=app.router.lifespan_context
        @asynccontextmanager
        async def with_meter(application):
            async with lifespan(application) as state:
                gateway=application.state.research_model
                gateways.append(gateway)
                binding=model_connections.role_choices()["primary"]
                gateway.ledger=Ledger(base/"fixture-ledger.sqlite3")
                ledger_id=base/"fixture-ledger.id"
                if ledger_id.exists():
                    gateway.ledger.identity=ledger_id.read_text(encoding="ascii")
                else:
                    ledger_id.write_text(gateway.ledger.provision(),encoding="ascii")
                if binding:
                    gateway.rates[(binding.connection_id,binding.version,binding.model)]=Rate(
                        "synthetic","CNY",20000,600000 if stage2_import or stage2_wire else 30000 if stage2_gate or stage2_restore else 90000,
                        25 if stage2_import or stage2_wire else 8,int(time.time())+300,1024,20000)
                yield state
        app.router.lifespan_context=with_meter
    return app
from test_tex_model_connections import MemoryProfile
profile=MemoryProfile(path)
profile.update(library=str(root))
second_connection=None
if stage2_guard=="binding":
    profile.update(base_url="",model_name="")
    profile.credentials.clear()
else:
    profile.connections.save("legacy-default",name="DeepSeek 模拟",base_url="https://first.test/v1",models=["deepseek-flash","deepseek-pro"],key="fixture" if metered else "")
    second_connection=profile.connections.save(None,name="OpenAI 模拟",base_url="https://second.test/v1",models=["gpt-5-mini"],key="fixture")
desktop_server.DesktopProfile=lambda path:profile
desktop_server.create_app=isolated
(path/"profile.json").write_text(json.dumps(dict(library=str(root))),encoding="utf8")
def offline(event,args):
    allowed={"127.0.0.1","::1","localhost",None}
    if event=="socket.getaddrinfo" and args[0] not in allowed: raise PermissionError("offline DNS")
    if event=="socket.connect" and args[1][0] not in allowed: raise PermissionError("offline")
sys.addaudithook(offline)
token=secrets.token_urlsafe(32)
listener=socket.socket()
listener.bind(("127.0.0.1",0))
port=listener.getsockname()[1]
url=f"http://127.0.0.1:{port}"
server=uvicorn.Server(uvicorn.Config(desktop_app(path,token),access_log=False,host="127.0.0.1",port=port,http="h11",ws="none",loop="asyncio"))
thread=threading.Thread(target=server.run,kwargs={"sockets":[listener]},daemon=True)
thread.start()
deadline=time.monotonic()+30
while not server.started and thread.is_alive() and time.monotonic()<deadline:time.sleep(.1)
if not server.started:
    raise RuntimeError("isolated desktop server failed to start")
window=webview.create_window("隔离验收",url+"/desktop/connect?session="+token,width=1350,height=900,hidden=False,text_select=True)
def js(s):
    return window.evaluate_js(s)
def wait(s,seconds=24,evaluate=js):
    t=time.time()
    while time.time()-t<seconds:
        if evaluate(s):return
        time.sleep(.2)
    raise RuntimeError(s+" "+str(evaluate("""typeof doc==='function' ? Array.from(doc().querySelectorAll('dialog'),
        d=>[d.open,d.className,d.textContent.slice(-450)]) : document.body.innerText.slice(0,500)""")))

def shot(name):
    from System import Action
    from System.IO import FileStream,FileMode
    from Microsoft.Web.WebView2.Core import CoreWebView2CapturePreviewImageFormat as Format
    form=window.native
    stream=FileStream(str(base/(name+".png")),FileMode.Create)
    tasks=[]
    def capture():
        tasks.append(form.browser.webview.CoreWebView2.CapturePreviewAsync(Format.Png,stream))
    form.Invoke(Action(capture))
    tasks[0].Wait()
    stream.Close()


def select_library(target,action):
    js("navigate('/desktop/settings')")
    wait("el('#settings nav button:nth-child(2)')!==null")
    js("tap('#settings nav button:nth-child(2)')")
    wait("el('#library-path')!==null && !el('#setup').hidden")
    js("el('#library-path').value="+json.dumps(str(target))+";tap('#open-library button[value="+action+"]')")
    time.sleep(1.8)
    wait("typeof navigate==='function' && location.pathname==='/desktop'")
    js("""window.doc=()=>document.querySelector('main iframe:not([hidden])').contentDocument;
        window.el=s=>doc().querySelector(s);window.tap=s=>el(s).click();void 0""")
    wait("el('#primary-model')?.options.length===3")


def key(name, code, modifiers=0):
    from System import Action
    for event in ("keyDown", "keyUp"):
        data = {"type":event,"key":name,"code":name,"modifiers":modifiers,
                "windowsVirtualKeyCode":code,"nativeVirtualKeyCode":code}
        if event == "keyDown" and name == "Enter":
            data["text"] = "\r"
            data["unmodifiedText"] = "\r"
        arguments = json.dumps(data)
        tasks = []
        def dispatch():
            control = window.native.browser.webview
            control.Focus()
            tasks.append(control.CoreWebView2.CallDevToolsProtocolMethodAsync("Input.dispatchKeyEvent",arguments))
        window.native.Invoke(Action(dispatch))
        tasks[0].Wait()


def verify_phase1():
    import base64
    import ctypes
    from Microsoft.Web.WebView2.Core import CoreWebView2Environment
    from app import research
    from app.research_import import write_workbook
    from test_research_phase1_followup import seed_legacy

    with db.connect(root) as c:
        seed_legacy(c,503,first=100)
        rows=research.portable(c)["rows"]
    source=next(r for r in rows if r["path"]==["供应链管理","供应链网络"])
    target=next(r for r in rows if r["path"]==["运营管理"])
    moved=source|{"path":["运营管理","供应链网络"],"exchange":source["exchange"]|{"parent":target["exchange"]["id"]}}
    scope=(source["exchange"]["source"],source["exchange"]["base"])
    payload=base64.b64encode(write_workbook([moved,target],scope=scope)).decode()
    js("navigate('/desktop/research')")
    wait("el('#rs-map-receipts h3')!==null")
    ratio=js("devicePixelRatio")
    if scale in ("1.25","2"):
        assert ratio==float(scale)
    print("WebView2",CoreWebView2Environment.GetAvailableBrowserVersionString(),
          "system DPI",ctypes.windll.user32.GetDpiForSystem(),"forced scale",scale,"devicePixelRatio",ratio)
    js("""window.press=(selector,text)=>[...doc().querySelectorAll(selector)].find(b=>b.textContent===text).click();
        const file=el('#rs-file'), transfer=new DataTransfer();
        transfer.items.add(new File([Uint8Array.from(atob("""+json.dumps(payload)+"""),char=>char.charCodeAt(0))],'scope.xlsx'));
        file.files=transfer.files;file.dispatchEvent(new Event('change'));tap('#rs-preview');void 0""")
    wait("el('#rs-omitted summary')?.textContent.includes('缺少')&&el('#rs-rows').textContent.includes('历史引用')")
    assert js("el('#rs-rows label input').disabled && el('#rs-rows').textContent.includes('受影响论文 1 篇')")
    js("tap('#rs-omitted summary')")
    shot("phase1-xlsx-conflicts")
    js("""tap('aside details summary');press('#rs-legacy button','旧分类 · 503');
        press('#rs-attrs button','选择本分类全部');el('[data-map-paper="100"]').click();
        const select=el('#rs-attrs select');select.value=[...select.options].find(o=>o.textContent.includes('供应链网络')).value;
        const frame=doc().defaultView, earlier=frame.fetch.bind(frame);
        frame.confirm=()=>true;
        frame.fetch=(...args)=>{
            const cmd=JSON.parse(args[1]?.body||'{}');
            if(cmd.action==='map-step'&&cmd.cursor===1)return Promise.reject(new Error('模拟中断'));
            return earlier(...args);
        };press('#rs-attrs button','确认所选归属');void 0""")
    wait("el('#rs-map-receipts details summary')?.textContent.includes('待映射 2')")
    shot("phase1-mapping-interrupted")
    js("window.previousMappingDoc=doc();doc().defaultView.location.reload();void 0")
    wait("doc()!==previousMappingDoc && el('#rs-map-receipts details summary')?.textContent.includes('待映射 2')")
    js("el('#rs-map-receipts').closest('aside details').querySelector('summary').click();void 0")
    wait("el('#rs-map-receipts details summary').offsetWidth>0")
    js("press('#rs-map-receipts button','继续剩余分段')")
    wait("el('#rs-map-receipts details summary')?.textContent.includes('已映射 502')")
    with db.connect(root) as c:
        tree=research.nodes(c)
        research.assign(c,tree,1,101,{"rev":1,"links":[]})
    js("""doc().defaultView.confirm=()=>true;
        press('#rs-map-receipts button','撤销整个映射批次');void 0""")
    wait("el('#rs-map-receipts details summary')?.textContent.includes('已撤销 501')")
    wait("[...doc().querySelectorAll('#rs-legacy button')].some(button=>button.textContent==='旧分类 · 502')")
    assert js("el('#rs-map-receipts details summary').offsetWidth>0 && el('#rs-map-receipts').innerText.includes('保留后来修改 1')")
    shot("phase1-mapping-receipt")
    with db.connect(root) as c:
        counts=dict(c.execute("SELECT outcome,count(*) FROM research_mapping_items GROUP BY outcome"))
        assert counts=={"kept":1,"reversed":501}
        assert research.state(c,101)["mode"]=="cleared" and research.state(c,100)["mode"]=="legacy"
        assert c.execute("SELECT count(*) FROM research_calls").fetchone()[0]==0
    assert not invocations and not searches
    print("PHASE1 PASS missing rows, referenced move, interruption/resume, 502 mapped, 501 reversed and one protected; M0 S0",base)


def verify_phase2():
    with db.connect(root) as c:
        c.execute("""UPDATE papers SET title='城市公共空间的可达性估计',author_keywords_json='["城市空间"]',
                    original_name='PRIVATE_FILE' WHERE id=2""")
        assert c.execute("UPDATE source_units SET original_text='PRIVATE_BODY' WHERE paper_id=2 AND kind<>'abstract'").rowcount
        notes=c.execute("INSERT INTO reading_notes(paper_id,model_name) VALUES(2,'synthetic')").lastrowid
        c.execute("INSERT INTO note_items(note_id,component,text_zh,state) VALUES(?,'results','PRIVATE_NOTES','ready')",(notes,))
    wait("el('tr[data-paper=\"2\"]')!==null")
    js("""window.press=(selector,text)=>[...doc().querySelectorAll(selector)].find(b=>b.textContent===text).click();
          tap('tr[data-paper="2"]');void 0""")
    wait("el('#rs-proposals button')!==null")
    js("""el('#rs-proposals').parentNode.open=true;press('#rs-proposals button','分析选项');
         const cap=el('dialog.rs-analysis input[placeholder="单批最高微单位"]');cap.value=60000;
         [...doc().querySelectorAll('dialog.rs-analysis label')].find(e=>e.textContent.includes('允许提出')).click();
         press('dialog.rs-analysis button','预览模型发送内容');void 0""")
    wait("el('dialog.rs-analysis pre')?.textContent.includes('proposal_scope')")
    assert not invocations and js("!el('dialog.rs-analysis pre').textContent.includes('PRIVATE_FILE')")
    shot("phase2-field-preview")
    js("press('dialog.rs-analysis button','仅授权本批');void 0")
    wait("el('dialog.rs-analysis')?.textContent.includes('已提交后台任务')")
    js("press('dialog.rs-analysis button','关闭');navigate('/desktop/research');void 0")
    wait("[...doc().querySelectorAll('button')].some(e=>e.textContent==='候选主题')")
    for _ in range(25):
        if invocations:
            break
        time.sleep(.2)
    assert len(invocations)==1 and not searches
    js("press('button','候选主题')")
    wait("el('section[aria-label=\"候选主题\"] summary')?.textContent.includes('公共空间研究')")
    js("""el('section[aria-label="候选主题"] details').open=true;void 0""")
    shot("phase2-candidate")
    js("""doc().defaultView.confirm=()=>true;press('section[aria-label="候选主题"] button','仅确认建立主题');void 0""")
    wait("el('section[aria-label=\"候选主题\"]').textContent.includes('主题已建立，待单独审核 1 篇')")
    shot("phase2-created-separately")
    with db.connect(root) as c:
        assert c.execute("SELECT count(*) FROM research_nodes WHERE name='公共空间研究'").fetchone()[0]==1
        assert not c.execute("SELECT 1 FROM research_links WHERE paper=2").fetchone()
        assert c.execute("SELECT count(*) FROM research_calls WHERE state='bounded'").fetchone()[0]==1
    print("PHASE2 PASS approval preview, one bounded model request, candidate creation left paper unmapped; M1 S0",base)


def verify_stage2_gate():
    import base64
    from app import research
    from app.model_connections import ModelBinding
    from app.research_review import analyze,record,source
    from test_research_phase1_followup import seed_legacy

    with db.connect(root) as c:
        seed_legacy(c,83,first=100)
        c.execute("UPDATE papers SET title='冻结组 · 供应链韧性 '||id WHERE id BETWEEN 100 AND 182")
        c.execute("UPDATE research_state SET mode='open' WHERE paper BETWEEN 100 AND 182")
        tree=research.nodes(c)
        assert analyze(c,list(range(100,183)),tree,1)=={"pending":83}
        c.execute("UPDATE papers SET title='拒绝组 · 两个可选关联' WHERE id=8")
        terms=[key for key,n in tree.items() if n["level"]==2]
        paper,_=source(c,8)
        record(c,paper,"ui-reject-demo",{"links":[{"topic":key,"role":"related","terms":[]} for key in terms]},"model",1)
        c.execute("UPDATE papers SET title='待核账 · 合成文献' WHERE id IN (2,3)")
    js("""window.press=(selector,text)=>[...doc().querySelectorAll(selector)].find(b=>b.textContent===text).click();
          navigate('/desktop/research');void 0""")
    wait("typeof el('#rs-audit')?.onclick==='function'")
    js("tap('#rs-audit');void 0")
    wait("el('#rs-review input[placeholder]')!==null")
    js("""window.filterAudit=value=>{const q=el('#rs-review input[placeholder]');q.value=value;q.dispatchEvent(new Event('input'))};
          filterAudit('冻结组');press('#rs-review button','选择全部匹配');
          el('#rs-review .review-row input[type=checkbox]').click();
          doc().querySelectorAll('#rs-review .review-row input[type=checkbox]')[1].click();
          const frame=doc().defaultView, earlier=frame.fetch.bind(frame);
          frame.confirm=()=>true;
          frame.fetch=async(...args)=>{const response=await earlier(...args);
              if(String(args[1]?.body||'').includes('review-freeze')){
                  window.frozen=true;
                  await new Promise(done=>setTimeout(done,1500));
              }
              return response;
          };
          press('#rs-review .actions button','采纳');void 0""")
    wait("window.frozen===true")
    with db.connect(root) as c:
        for pid in (100,101,102):
            research.assign(c,tree,1,pid,{"rev":0,"links":[]})
        seed_legacy(c,3,first=183)
        c.execute("UPDATE papers SET title='冻结组 · 供应链韧性 '||id WHERE id BETWEEN 183 AND 185")
        c.execute("UPDATE research_state SET mode='open' WHERE paper BETWEEN 183 AND 185")
        analyze(c,[183,184,185],tree,1)
    wait("el('#notice')?.textContent.includes('已处理 78，跳过 3')")
    shot("stage2-frozen-receipt")
    with db.connect(root) as c:
        assert c.execute("SELECT count(*) FROM research_decisions WHERE action='accept'").fetchone()[0]==78
        assert not c.execute("SELECT 1 FROM research_links WHERE paper>=181").fetchone()
    wait("el('#rs-review input[placeholder]')!==null")
    js("""filterAudit('拒绝组');press('#rs-review .review-row button','仅拒绝所选目标');void 0""")
    wait("""el('details[aria-label="逐目标拒绝"] summary')?.textContent.includes('1')""")
    js("""filterAudit('拒绝组');press('#rs-review .review-row button','仅拒绝所选目标');void 0""")
    wait("""el('details[aria-label="逐目标拒绝"] summary')?.textContent.includes('2')""")
    js("""el('details[aria-label="逐目标拒绝"]').open=true;
        doc().querySelector('details[aria-label="逐目标拒绝"] button').click();void 0""")
    wait("""el('details[aria-label="逐目标拒绝"] summary')?.textContent.includes('1')""")
    assert not invocations
    shot("stage2-target-reconsider")
    with db.connect(root) as c:
        reject=c.execute("SELECT target FROM research_target_refusals WHERE paper=8").fetchone()[0][5:]
    candidate_name=tree[reject]["name"]
    gateway,=gateways
    original=profile.connections.role_choices()["primary"]
    alternate=ModelBinding(connection_id=second_connection,version=1,model="gpt-5-mini")
    gateway.rates[(alternate.connection_id,alternate.version,alternate.model)]=next(iter(gateway.rates.values()))
    profile.connections.select_role("primary",alternate)
    scope_controls()
    ignored=sorted((set(range(1,11))|set(range(100,186)))-{8})
    js(f"setScope({ignored},1);void 0")
    wait("el('dialog.rs-analysis[open]')?.textContent.includes('gpt-5-mini')")
    assert not js("el('dialog.rs-analysis[open] pre').textContent.includes("+json.dumps(candidate_name)+")")
    shot("stage2-refusal-model-switch")
    js("closeAnalysis();void 0")
    profile.connections.select_role("primary",original)
    open_import_fixture(grant=False)
    encoded=base64.b64encode((root/"pdfs/8.pdf").read_bytes()).decode("ascii")
    js("window.fixturePdf=Uint8Array.from(atob("+json.dumps(encoded)+"),letter=>letter.charCodeAt(0));uploadFixture([8],false,false,true);void 0")
    wait("el('#batch-summary')?.textContent.includes('重复 1')",35)
    shot("stage2-refusal-duplicate")
    with db.connect(root) as c:
        assert c.execute("SELECT target FROM research_target_refusals WHERE paper=8").fetchone()[0]=="node:"+reject
        assert not c.execute("SELECT 1 FROM research_links WHERE paper=8").fetchone()
    assert not invocations
    js("""navigate('/desktop/research');window.doc=()=>document.querySelector('main iframe:not([hidden])').contentDocument;void 0""")
    js("tap('#rs-billing');void 0")
    wait("""el('dialog[aria-label="额度与核账"]')?.open""")
    js("""el('input[aria-label="本库月限额微单位"]').value=20000;
          el('input[aria-label="本库每月请求上限"]').value=2;
          press('dialog button','保存本库额度');void 0""")
    for _ in range(30):
        with db.connect(root) as c:
            row=c.execute("SELECT monthly FROM research_budgets").fetchone()
        if row:
            break
        time.sleep(.1)
    assert row and row[0]==20000
    js("""press('dialog[aria-label="额度与核账"] button','关闭');tap('#rs-scope');void 0""")
    js("""el('dialog input[aria-label="排除论文编号"]').value=[1,3,4,5,6,7,8,9,10,...Array.from({length:86},(_,i)=>i+100)].join(',');
          el('dialog input[placeholder="单批最高微单位"]').value=20000;
          press('dialog button','预览模型发送内容');void 0""")
    wait("""el('dialog details[aria-label="冻结论文编号"] p')?.textContent==='2'""")
    assert not invocations
    shot("stage2-frozen-quote")
    js("press('dialog button','仅授权本批');void 0")
    wait("el('dialog.rs-analysis[open]')?.innerText.includes('已提交后台任务')")
    js("press('dialog.rs-analysis[open] button','关闭');void 0")
    for _ in range(40):
        with db.connect(root) as c:
            if c.execute("SELECT 1 FROM research_calls WHERE state='unknown'").fetchone():
                break
        time.sleep(.2)
    assert len(invocations)==1
    js("tap('#rs-billing');void 0")
    wait("""el('dialog input[aria-label="账单实际金额微单位"]')!==null""")
    js("""el('input[aria-label="账单实际金额微单位"]').value=12000;
          el('input[aria-label="账单凭证编号"]').value='模拟账单-003';
          press('dialog button','确认核账');void 0""")
    wait("el('dialog[aria-label=\"额度与核账\"]')?.textContent.includes('已核实际费用')")
    shot("stage2-reconciled")
    with db.connect(root) as c:
        assert tuple(c.execute("SELECT state,reserve FROM research_calls").fetchone())==("unknown",20000)
    assert len(invocations)==1 and not searches
    print("STAGE2 GATE PASS B10 81/78/3, B12 selective reconsider M0 S0, C frozen quote/reconcile M1 S0",base,flush=True)
    js("""press('dialog[aria-label="额度与核账"] button','关闭');void 0""")
    with db.connect(root) as c:
        seed_legacy(c,4,first=300)
        c.execute("UPDATE papers SET title='续办组 · 供应链韧性 '||id WHERE id BETWEEN 300 AND 303")
        c.execute("UPDATE research_state SET mode='open' WHERE paper BETWEEN 300 AND 303")
        assert analyze(c,list(range(300,304)),tree,1)=={"pending":4}
        c.execute("""CREATE TRIGGER fixture_ui_failure BEFORE INSERT ON research_links
                     WHEN NEW.paper=302 BEGIN SELECT RAISE(ABORT,'synthetic'); END""")
    js("tap('#rs-audit');void 0")
    wait("""el('#rs-review')?.textContent.includes('续办组')""")
    js("""filterAudit('续办组');press('#rs-review button','选择全部匹配');window.frozen=false;
          press('#rs-review .actions button','采纳');void 0""")
    wait("window.frozen===true")
    other=webview.create_window("隔离审核 · 第二窗口",url+"/desktop/connect?session="+token,width=950,height=720)
    try:
        assert other.events.loaded.wait(20)
        execute=other.evaluate_js
        wait("typeof navigate==='function'",evaluate=execute)
        execute("navigate('/desktop/research');void 0")
        execute("""window.doc=()=>document.querySelector('main iframe:not([hidden])').contentDocument;
            window.el=s=>doc().querySelector(s);void 0""")
        wait("typeof el('#rs-audit')?.onclick==='function'",evaluate=execute)
        execute("el('#rs-audit').click();void 0")
        wait("""el('details[aria-label="冻结审核清单"] .review-row')?.textContent.includes('4 篇')""",evaluate=execute)
        execute("""doc().defaultView.confirm=()=>true;
            el('details[aria-label="冻结审核清单"]').open=true;
            el('details[aria-label="冻结审核清单"] button').click();void 0""")
        wait("el('#notice')?.textContent.includes('#302')",evaluate=execute)
        wait("el('#notice')?.textContent.includes('#302')")
        shot("stage2-two-window-receipt")
    finally:
        other.destroy()
    with db.connect(root) as c:
        assert [r[0] for r in c.execute("SELECT paper FROM research_links WHERE paper>=300 ORDER BY paper")]==[300,301,303]
        c.execute("DROP TRIGGER fixture_ui_failure")
    print("B11 two WebView2 windows shared one frozen batch; 3 writes and injected failure #302",base,flush=True)


def verify_stage2_restart():
    from app import research
    from test_research_phase1_followup import seed_legacy

    js("navigate('/desktop/research');void 0")
    wait("typeof el('#rs-audit')?.onclick==='function'")
    js("tap('#rs-audit');void 0")
    wait("""el('details[aria-label="冻结审核清单"] .review-row')?.textContent.includes('4 篇 · 已完成 3')""")
    js("""doc().defaultView.confirm=()=>true;
        window.press=(selector,text)=>[...doc().querySelectorAll(selector)].find(b=>b.textContent===text).click();
        el('details[aria-label="冻结审核清单"]').open=true;
        el('details[aria-label="冻结审核清单"] button').click();void 0""")
    wait("el('#notice')?.textContent.includes('已处理 1，跳过 3')")
    shot("stage2-resumed")
    with db.connect(root) as c:
        assert c.execute("SELECT count(*) FROM research_decisions WHERE paper>=300").fetchone()[0]==4
        tree=research.nodes(c)
        research.assign(c,tree,1,300,{"rev":1,"links":[]})
    js("press('#rs-review button','撤销最近一批');void 0")
    wait("el('#notice')?.textContent.includes('已处理 3，跳过 1') && el('#notice').textContent.includes('#300')")
    shot("stage2-undo-protected")
    js("tap('#rs-billing');void 0")
    wait("""el('dialog[aria-label="额度与核账"]')?.textContent.includes('已核实际费用')""")
    with db.connect(root) as c:
        assert research.state(c,300)["mode"]=="cleared"
        assert not c.execute("SELECT 1 FROM research_links WHERE paper>=300").fetchone()
        assert tuple(c.execute("SELECT state,reserve FROM research_calls").fetchone())==("unknown",20000)
    assert not invocations and not searches
    print("B11 restart retried just #302; inverse kept manual #300. C05 ledger unchanged on restart. M0 S0",base,flush=True)
    second=base/"separate-quota-library"
    db.initialize(second)
    with db.connect(second) as c:
        seed_legacy(c,1,first=40)
        c.execute("UPDATE papers SET title='另库 · 合成文献',author_keywords_json='[\"模拟\"]' WHERE id=40")
        c.execute("UPDATE research_state SET mode='open' WHERE paper=40")
        research.publish(c,{},dict(rows=[dict(path=["另库领域","合成主题"])]))
    select_library(second,"open")
    js("navigate('/desktop/research');void 0")
    wait("typeof el('#rs-scope')?.onclick==='function'")
    js("""window.press=(selector,text)=>[...doc().querySelectorAll(selector)].find(b=>b.textContent===text).click();
        tap('#rs-billing');void 0""")
    wait("""el('dialog[aria-label="额度与核账"]')?.open""")
    assert js("""el('input[aria-label="本库月限额微单位"]').value===''""")
    assert not js("""el('dialog[aria-label="额度与核账"]').textContent.includes('已核实际费用')""")
    shot("stage2-second-library-budget")
    js("""press('dialog[aria-label="额度与核账"] button','关闭');tap('#rs-scope');
          el('dialog input[placeholder="单批最高微单位"]').value=19999;
          press('dialog.rs-analysis[open] button','预览模型发送内容');void 0""")
    wait("el('dialog.rs-analysis[open]')?.textContent.includes('超出单批上限')")
    js("""el('dialog input[placeholder="单批最高微单位"]').value=20000;
          press('dialog.rs-analysis[open] button','预览模型发送内容');void 0""")
    wait("""el('dialog details[aria-label="冻结论文编号"] p')?.textContent==='40'""")
    js("press('dialog.rs-analysis[open] button','仅授权本批');void 0")
    wait("el('dialog.rs-analysis[open]')?.textContent.includes('已提交后台任务')")
    js("press('dialog.rs-analysis[open] button','关闭');navigate('/desktop/tasks');void 0")
    wait("doc().body.textContent.includes('共享额度不足')")
    shot("stage2-shared-quota-block")
    with db.connect(second) as c:
        assert not c.execute("SELECT 1 FROM research_calls").fetchone()
    select_library(root,"open")
    js("navigate('/desktop/research');void 0")
    wait("typeof el('#rs-billing')?.onclick==='function'")
    js("tap('#rs-billing');void 0")
    wait("""el('dialog[aria-label="额度与核账"]')?.textContent.includes('已核实际费用')""")
    assert js("""el('input[aria-label="本库月限额微单位"]').value==='20000'""")
    assert not invocations and not searches
    print("C04 second native library saw separate settings and shared cap; batch ceiling rejected; no additional request. M0 S0",base,flush=True)


def verify_stage2_filter():
    from app import research
    with db.connect(root) as c:
        research.publish(c,research.nodes(c),{"rows":[{"path":["PRIVATE_A","同名"]},{"path":["PRIVATE_B","同名"]}]})
    wait("el('#agent-instruction')!==null && el('#subjects button')!==null")
    js("""window.press=(selector,text)=>[...doc().querySelectorAll(selector)].find(b=>b.textContent===text).click();
        el('.library-agent-filter').open=true;
        el('#agent-instruction').value='标题包含合成论文、研究同名';
        el('#agent-filter-form button[type=submit]').click();void 0""")
    wait("el('#agent-filter-preview')?.textContent.includes('同名主题') && el('#agent-filter-preview').textContent.includes('合成论文')")
    shot("stage2-filter-local")
    js("""const frame=doc().defaultView;
        frame.prompt=()=>20000;window.consents=0;
        frame.confirm=message=>{window.previewMessage=message;window.consents++;return false};
        tap('#rs-parse');void 0""")
    wait("window.consents===1")
    assert not invocations and js("window.previewMessage.endsWith('研究同名') && !window.previewMessage.includes('PRIVATE')")
    js("""doc().defaultView.confirm=()=>true;tap('#rs-parse');void 0""")
    wait("el('#agent-filter-preview')?.textContent.includes('Example')")
    shot("stage2-filter-model")
    js("""tap('#rs-parse');press('#agent-filter-preview button','应用已识别条件');void 0""")
    wait("el('#agent-filter-summary')?.textContent.includes('Example')")
    js("""const field=el('#agent-instruction');field.value='标题包含合成论文、研究PRIVATE_A / 同名';
        field.dispatchEvent(new Event('input'));el('#agent-filter-form button[type=submit]').click();void 0""")
    wait("el('#agent-filter-preview')?.textContent.includes('主题') && !el('#agent-filter-preview').textContent.includes('同名主题')")
    assert len(invocations)==1 and not searches
    shot("stage2-filter-corrected")
    print("C08 native local preview, consent cancel, model preview, repeat apply and local path correction. M1 S0",base,flush=True)


def open_import_fixture(grant=True):
    import base64

    if grant:
        js("navigate('/desktop/research');void 0")
        wait("typeof el('#rs-scope')?.onclick==='function'")
        js("""window.press=(selector,text)=>[...doc().querySelectorAll(selector)].find(b=>b.textContent===text).click();
        doc().defaultView.confirm=()=>true;tap('#rs-scope');
        el('dialog input[aria-label="排除论文编号"]').value='1,2,4,5,6,7,8,9,10';
        el('dialog input[placeholder="单批最高微单位"]').value=400000;
        press('dialog.rs-analysis button','预览模型发送内容');void 0""")
        wait("""el('dialog details[aria-label="冻结论文编号"] p')?.textContent==='3'""")
        js("press('dialog.rs-analysis button','授权未来 30 天勾选的新导入');void 0")
        wait("el('dialog.rs-analysis')?.textContent.includes('已授权')")
        assert not invocations
        js("press('dialog.rs-analysis button','关闭');void 0")
    js("""navigate('/import');
        window.doc=()=>document.querySelector('dialog[open] iframe:not([hidden])').contentDocument;void 0""")
    wait("el('#import-form')?.dataset.limit==='20'")
    payload=base64.b64encode(paper_content()).decode("ascii")
    js("window.fixturePdf=Uint8Array.from(atob("+json.dumps(payload)+"),letter=>letter.charCodeAt(0));void 0")
    js(r"""window.uploadFixture=(items,authorized=true,doi=false,unchanged=false)=>{
        const target=doc().defaultView, transfer=new target.DataTransfer();
        for(const [index,number] of items.entries())transfer.items.add(new target.File(
            [window.fixturePdf,unchanged?'':'\n% synthetic native test '+number+'\n'],`fixture-${number}-${index}.pdf`,{type:'application/pdf'}));
        const input=el('#files');input.files=transfer.files;
        input.dispatchEvent(new target.Event('change',{bubbles:true}));
        el('#import-form [name=classify]').checked=authorized;
        if(doi)el('#import-form [name=doi]').checked=true;
        const button=el('#import-form button[type=submit]');button.click();button.click();
    };void 0""")


def verify_stage2_import():
    open_import_fixture()
    js("uploadFixture([101]);void 0")
    wait("el('#batch-summary')?.textContent.includes('已入库 1')",45)
    deadline=time.monotonic()+30
    while not invocations and time.monotonic()<deadline:
        time.sleep(.2)
    assert len(invocations)==1
    js("uploadFixture([101]);void 0")
    wait("el('#batch-summary')?.textContent.includes('重复 1')",45)
    with db.connect(root) as c:
        assert c.execute("SELECT count(*) FROM import_batches").fetchone()[0]==2
        assert c.execute("SELECT count(*) FROM papers WHERE id>10").fetchone()[0]==1
        assert c.execute("SELECT count(*) FROM research_suggestions WHERE paper>10 AND origin='model' AND status='pending'").fetchone()[0]==1
        assert not c.execute("SELECT 1 FROM research_links WHERE paper>10").fetchone()
    assert len(invocations)==1
    shot("stage2-import-duplicate")
    js("uploadFixture(Array.from({length:21},(_,i)=>201+i));void 0")
    wait("el('#form-error')?.textContent.includes('20')")
    with db.connect(root) as c:
        assert c.execute("SELECT count(*) FROM import_batches").fetchone()[0]==2
    shot("stage2-import-rejected-limit")
    js("uploadFixture([...Array.from({length:17},(_,i)=>301+i),301,302,303]);void 0")
    wait("el('#batch-summary')?.textContent.includes('已入库 17') && el('#batch-summary').textContent.includes('重复 3')",120)
    deadline=time.monotonic()+105
    while len(invocations)<18 and time.monotonic()<deadline:
        time.sleep(.3)
    assert len(invocations)==18 and not searches
    shot("stage2-import-20")
    with db.connect(root) as c:
        assert c.execute("SELECT count(*) FROM research_calls").fetchone()[0]==18
        assert not c.execute("SELECT 1 FROM research_links WHERE paper>10").fetchone()
    print("B01 native import and duplicate M1 S0. B02 native 20 files/17 model requests and 21 rejected M17 S0",base,flush=True)
    js("uploadFixture([500],false);void 0")
    wait("el('#batch-summary')?.textContent.includes('共 1 份') && el('#batch-summary').textContent.includes('已入库 1')",40)
    shot("stage2-import-local-only")
    with db.connect(root) as c:
        assert c.execute("SELECT classify FROM import_policy ORDER BY batch DESC LIMIT 1").fetchone()[0]==0
        assert c.execute("SELECT count(*) FROM research_calls").fetchone()[0]==18
    print("B04 native local-only import completed without a new model or search request. M0 S0",base,flush=True)


def verify_stage2_import_restart():
    from app import research

    with db.connect(root) as c:
        pid=c.execute("SELECT min(id) FROM papers WHERE id>10").fetchone()[0]
        assert c.execute("SELECT count(*) FROM research_calls").fetchone()[0]==18
        ignored=[row[0] for row in c.execute("SELECT id FROM papers WHERE id<>?",(pid,))]
    scope_controls()
    js(f"setScope({ignored},1);void 0")
    wait("el('dialog.rs-analysis[open]')?.textContent.includes('复用 1 篇')")
    assert not js("[...el('dialog.rs-analysis[open]').querySelectorAll('button')].some(x=>x.textContent==='仅授权本批')")
    shot("stage2-reuse-after-restart")
    js("closeAnalysis();navigate('/desktop');void 0")
    selector=json.dumps(f'tr[data-paper="{pid}"]')
    wait(f"el({selector})!==null")
    js(f"tap({selector});void 0")
    wait("el('#rs-proposals')?.textContent.includes('采纳')")
    js("""doc().defaultView.confirm=()=>true;
        el('#rs-proposals').parentNode.open=true;press('#rs-proposals .review-row button','采纳');void 0""")
    wait("[...doc().querySelectorAll('#rs-proposals button')].some(b=>b.textContent==='只读重评')")
    js("el('#rs-proposals').parentNode.open=true;press('#rs-proposals button','只读重评');void 0")
    js("""el('dialog.rs-analysis[open] input[placeholder="单批最高微单位"]').value=20000;
        press('dialog.rs-analysis[open] button','预览模型发送内容');void 0""")
    wait("el('dialog.rs-analysis[open]')?.textContent.includes('复用 1 篇')")
    shot("stage2-reuse-readonly")
    with db.connect(root) as c:
        assert research.state(c,pid)["mode"]=="manual"
        assert c.execute("SELECT count(*) FROM research_calls").fetchone()[0]==18
    assert not invocations and not searches
    print("C01 native import cache reused after restart and in explicit read-only reevaluation. M0 S0 after original M1",base,flush=True)


def verify_stage2_doi():
    with db.connect(root) as c:
        c.execute("""UPDATE papers SET title='Synthetic duplicate '||(700+id),verified_doi='10.5555/qa-'||(700+id),
            doi_state='verified',doi_metadata_json='{}' WHERE id IN (1,2)""")
    open_import_fixture()
    for number,decision in ((701,"跳过"),(702,"单独入库")):
        release_reply.clear()
        js(f"uploadFixture([{number}],true,true);void 0")
        deadline=time.monotonic()+18
        while number not in searches and time.monotonic()<deadline:
            time.sleep(.15)
        assert number in searches and not invocations
        release_reply.set()
        wait("el('#batch-summary')?.textContent.includes('等待确认 1')",35)
        shot(f"stage2-doi-wait-{number}")
        js("press('#batch-files button',"+json.dumps(decision)+");void 0")
        expected="已跳过 1" if number==701 else "已入库 1"
        wait("el('#batch-summary')?.textContent.includes("+json.dumps(expected)+")",35)
        shot(f"stage2-doi-decided-{number}")
    deadline=time.monotonic()+20
    while not invocations and time.monotonic()<deadline:
        time.sleep(.15)
    assert searches==[701,702] and len(invocations)==1
    with db.connect(root) as c:
        assert not c.execute("SELECT 1 FROM research_links WHERE paper>10").fetchone()
        assert c.execute("SELECT count(*) FROM research_calls").fetchone()[0]==1
    print("B03 native delayed DOI duplicate decisions then skip M0 S1 and keep separate M1 S1",base,flush=True)


def verify_stage2_guard():
    if not restart:
        scope_controls()
        js("setScope([1,3,4,5,6,7,8,9,10],1);void 0")
        message={"domain":"无可用主题","binding":"未配置主模型","consent":"仅授权本批"}[stage2_guard]
        wait("el('dialog.rs-analysis[open]')?.textContent.includes("+json.dumps(message)+")")
        shot(f"stage2-start-{stage2_guard}-preview")
        js("closeAnalysis();void 0")
        open_import_fixture(grant=False)
        js("uploadFixture([811],true);void 0")
        wait("el('#batch-summary')?.textContent.includes('已入库 1')",40)
        shot(f"stage2-start-{stage2_guard}-import")
    else:
        js("navigate('/desktop/papers/11');void 0")
        wait("el('#pdf-image')?.naturalWidth>0 || el('#pdf-panes img')?.naturalWidth>0",30)
        shot(f"stage2-start-{stage2_guard}-restart")
    with db.connect(root) as c:
        assert c.execute("SELECT storage_state FROM papers WHERE id=11").fetchone()[0]=="ready"
        assert not c.execute("SELECT 1 FROM research_grants").fetchone()
        assert not c.execute("SELECT 1 FROM research_calls").fetchone()
        assert not c.execute("SELECT 1 FROM research_links WHERE paper=11").fetchone()
    assert not invocations and not searches
    print(f"B04 native {stage2_guard} {'restart/read' if restart else 'import'} M0 S0",base,flush=True)


def verify_stage2_restore():
    import sqlite3
    from app import research
    from test_research_phase1_followup import seed_legacy

    ignored=[1,3,4,5,6,7,8,9,10]
    document_backup=base/"isolated-unknown.zip"
    restored=base/"restored-unknown"
    if not restart:
        with db.connect(root) as c:
            c.execute("UPDATE papers SET title='待核账 · 合成恢复' WHERE id=2")
        scope_controls()
        js(f"setScope({ignored},1);void 0")
        wait("el('dialog.rs-analysis[open] details p')?.textContent==='2'")
        js("confirmBatch();void 0")
        wait("el('dialog.rs-analysis[open]')?.textContent.includes('已提交后台任务')")
        deadline=time.monotonic()+20
        while time.monotonic()<deadline:
            with db.connect(root) as c:
                unknown=c.execute("SELECT id FROM research_calls WHERE state='unknown' AND reserve=20000").fetchone()
            if unknown:
                break
            time.sleep(.2)
        assert unknown and len(invocations)==1
        with sqlite3.connect(gateways[0].ledger.path) as ledger:
            ledger.execute("UPDATE holds SET month='2025-12' WHERE id=?",(unknown[0],))
        js("closeAnalysis();navigate('/desktop/settings');void 0")
        wait("el('#backup-form button.primary')?.disabled===false")
        js("el('#backup-path').value="+json.dumps(str(document_backup))+";tap('#backup-form button.primary');void 0")
        wait("el('#notice')?.textContent.includes('已备份到')",60)
        shot("stage2-unknown-backup")
        js("el('#restore-path').value="+json.dumps(str(document_backup))+";el('#restore-parent').value="+json.dumps(str(base))+
           ";el('#restore-name').value="+json.dumps(restored.name)+";tap('#restore-form button.primary');void 0")
        wait("el('#open-restored')?.hidden===false",60)
        assert (restored/"library.sqlite3").is_file()
        shot("stage2-unknown-restore-validation")
        print("C05 initial native timeout and synthetic prior-month backup/restore. M1 S0",base,flush=True)
        return

    scope_controls()
    js("tap('#rs-billing');void 0")
    wait("""el('dialog[aria-label="额度与核账"]')?.textContent.includes('2025-12 · 20000')""")
    shot("stage2-unknown-prior-period")
    select_library(restored,"open")
    scope_controls()
    js("tap('#rs-billing');void 0")
    wait("""el('dialog[aria-label="额度与核账"]')?.textContent.includes('结果未知 · 2025-12 · 20000')""")
    assert not js("""[...el('dialog[aria-label="额度与核账"]').querySelectorAll('button')].some(b=>b.textContent==='确认核账')""")
    shot("stage2-unknown-restored")
    js("""press('dialog[aria-label="额度与核账"] button','关闭');void 0""")
    js(f"setScope({ignored},1);void 0")
    wait("el('dialog.rs-analysis[open]')?.textContent.includes('该论文有待核账请求')")
    assert not js("[...el('dialog.rs-analysis[open]').querySelectorAll('button')].some(b=>b.textContent==='仅授权本批')")
    shot("stage2-restored-replay-blocked")
    with db.connect(restored) as c:
        assert tuple(c.execute("SELECT state,reserve FROM research_calls").fetchone())==("unknown",20000)
        assert not c.execute("SELECT 1 FROM research_quotes WHERE revoked=0 AND purpose<>'classify'").fetchone()
    other=base/"another-library"
    db.initialize(other)
    with db.connect(other) as c:
        seed_legacy(c,1,first=41)
        c.execute("UPDATE papers SET title='另库 · 本月研究',author_keywords_json='[\"合成\"]' WHERE id=41")
        c.execute("UPDATE research_state SET mode='open' WHERE paper=41")
        research.publish(c,{},dict(rows=[dict(path=["另库领域","本月主题"])]))
    js("closeAnalysis();void 0")
    select_library(other,"open")
    scope_controls()
    js("setScope([],1);void 0")
    wait("el('dialog.rs-analysis[open] details p')?.textContent==='41'")
    js("confirmBatch();void 0")
    wait("el('dialog.rs-analysis[open]')?.textContent.includes('已提交后台任务')")
    js("closeAnalysis();navigate('/desktop/tasks');void 0")
    wait("doc().body.textContent.includes('共享额度不足')")
    shot("stage2-unknown-cross-library")
    assert not invocations and not searches
    print("C05 prior-month unknown survived native restart and restored library; replay and other-library reserve blocked. M0 S0",base,flush=True)


def scope_controls():
    js("navigate('/desktop/research');void 0")
    wait("typeof el('#rs-scope')?.onclick==='function'")
    js("""window.press=(selector,text)=>[...doc().querySelectorAll(selector)].find(b=>b.textContent===text).click();
        window.sendPreview=()=>press('dialog.rs-analysis[open] button','预览模型发送内容');
        window.setScope=(ignored,group,abstract=false)=>{
            if(!el('dialog.rs-analysis[open]'))tap('#rs-scope');
            const dialog=el('dialog.rs-analysis[open]');
            dialog.querySelector('input[aria-label="排除论文编号"]').value=ignored.join(',');
            dialog.querySelector('input[aria-label="每次请求最多篇数"]').value=group;
            dialog.querySelector('input[placeholder="单批最高微单位"]').value=60000;
            [...dialog.querySelectorAll('label')].find(x=>x.textContent==='发送作者摘要').querySelector('input').checked=abstract;
            sendPreview();
        };
        window.confirmBatch=()=>press('dialog.rs-analysis[open] button','仅授权本批');
        window.closeAnalysis=()=>press('dialog.rs-analysis[open] button','关闭');void 0""")


def wait_research_item(paper,status):
    deadline=time.monotonic()+23
    while time.monotonic()<deadline:
        with db.connect(root) as c:
            row=c.execute("SELECT state FROM research_items WHERE paper=? ORDER BY run DESC LIMIT 1",(paper,)).fetchone()
        if row and row[0]==status:
            return
        time.sleep(.2)
    raise RuntimeError(f"Paper #{paper}, expected {status}, current {row}")


def verify_stage2_manual():
    from app import organization,research

    with db.connect(root) as c:
        c.execute("UPDATE papers SET title='人工改动组 · '||id WHERE id BETWEEN 2 AND 4")
        tree=research.nodes(c)
        topic,= [item["parent"] for item in tree.values() if item["name"].startswith("冲击传播")]
        term,= [item["id"] for item in tree.values() if item["parent"]==topic and item["name"].startswith("冲击传播")]
        research.assign(c,tree,1,3,{"rev":0,"links":[{"topic":topic,"role":"core","terms":[term]}]})
        organization.replace_tags(c,4,["待移除自由标签"],"user")
        c.execute("UPDATE papers SET tags_confirmed=1 WHERE id=4")

    scope_controls()
    def select(paper):
        js("navigate('/desktop');void 0")
        selector=json.dumps(f'tr[data-paper="{paper}"]')
        wait(f"el({selector})!==null")
        js(f"tap({selector});void 0")
        wait("el('#detail-title')?.textContent.includes("+json.dumps(f"人工改动组 · {paper}")+") && el('#rs-links button')!==null")

    for paper in (2,3,4):
        release_reply.clear()
        if paper==3:
            select(3)
            js("""el('#rs-proposals').parentNode.open=true;press('#rs-proposals button','只读重评');
                el('dialog.rs-analysis[open] input[placeholder="单批最高微单位"]').value=20000;sendPreview();void 0""")
        else:
            ignored=sorted(set(range(1,11))-{paper})
            js(f"navigate('/desktop/research');setScope({ignored},1);void 0")
        wait(f"el('dialog.rs-analysis[open] details p')?.textContent==='{paper}'")
        js("confirmBatch();void 0")
        wait("el('dialog.rs-analysis[open]')?.textContent.includes('已提交后台任务')")
        js("closeAnalysis();void 0")
        wait_research_item(paper,"sending")
        if paper!=3:
            select(paper)
        if paper==2:
            js("""el('#rs-links select[aria-label="选择研究主题"]').selectedIndex=1;
                press('#rs-links button','设为核心');void 0""")
            wait("el('#rs-links')?.textContent.includes('核心 · ')")
        elif paper==3:
            js("tap('#rs-links .rs-chip');void 0")
            wait("el('#rs-links .rs-chip')===null")
        else:
            js("""tap('#edit-tags');window.doc=()=>document.querySelector('dialog[open] iframe:not([hidden])').contentDocument;void 0""")
            wait("el('[data-remove-tag]')!==null")
            js("tap('[data-remove-tag]');tap('#save-organization');void 0")
            wait("el('#organization-message')?.textContent.includes('已保存')")
        release_reply.set()
        wait_research_item(paper,"stale")
        shot(f"stage2-late-manual-{paper}")
        if paper==4:
            js("""navigate('/desktop');window.doc=()=>document.querySelector('main iframe:not([hidden])').contentDocument;void 0""")
    with db.connect(root) as c:
        assert len(research.state(c,2,tree)["links"])==1
        assert research.state(c,3,tree)["excluded"]==[term]
        assert not c.execute("SELECT 1 FROM paper_tags WHERE paper_id=4").fetchone()
        assert c.execute("SELECT count(*) FROM research_calls").fetchone()[0]==3
    assert len(invocations)==3 and not searches
    print("B08 native manual core, term removal and free tag removal made each held response stale. Each M1 S0",base,flush=True)


def verify_stage2_runs():
    from dataclasses import replace

    with db.connect(root) as c:
        c.execute("UPDATE papers SET title='补项组 · '||id WHERE id BETWEEN 2 AND 5")
        c.execute("UPDATE papers SET title='停止组 · '||id WHERE id BETWEEN 6 AND 8")
    scope_controls()
    gateway,=gateways
    key,rate=next(iter(gateway.rates.items()))
    del gateway.rates[key]
    js("setScope([1,6,7,8,9,10],4);void 0")
    wait("el('dialog.rs-analysis[open]')?.textContent.includes('未配置可执行的费用上界')")
    gateway.rates[key]=replace(rate,maximum=0)
    js("sendPreview();void 0")
    wait("el('dialog.rs-analysis[open]')?.textContent.includes('无可靠价格或请求上界')")
    gateway.rates[key]=rate
    ident=gateway.ledger.identity
    gateway.ledger.identity=None
    js("sendPreview();void 0")
    wait("el('dialog.rs-analysis[open]')?.textContent.includes('共享账本')")
    shot("stage2-missing-ledger")
    assert not invocations
    gateway.ledger.identity=ident
    print("C03 native missing rate, missing safe ceiling, or missing shared ledger. M0 S0",base,flush=True)
    js("sendPreview();void 0")
    wait("""el('dialog details[aria-label="冻结论文编号"] p')?.textContent==='2、3、4、5'""")
    js("confirmBatch();void 0")
    wait("el('dialog.rs-analysis[open]')?.textContent.includes('已提交后台任务')")
    js("closeAnalysis();navigate('/desktop/tasks');void 0")
    wait("[...doc().querySelectorAll('tr')].some(r=>r.textContent.includes('研究任务 #2') && r.textContent.includes('3 / 4'))",35)
    shot("stage2-partial-task")
    js("navigate('/desktop/research');setScope([1,6,7,8,9,10],1);void 0")
    wait("el('dialog.rs-analysis[open]')?.innerText.includes('复用 3 篇')")
    assert len(invocations)==1
    shot("stage2-partial-requote")
    js("confirmBatch();void 0")
    wait("el('dialog.rs-analysis[open]')?.textContent.includes('已提交后台任务')")
    deadline=time.monotonic()+20
    while len(invocations)<2 and time.monotonic()<deadline:
        time.sleep(.15)
    assert [len(x) for x in invocations]==[4,1] and invocations[1]==invocations[0][-1:]
    with db.connect(root) as c:
        assert c.execute("SELECT count(*) FROM research_cache").fetchone()[0]==4
    print("C06 native partial 3/4 and approved missing-only quote. M2 S0",base,flush=True)
    js("closeAnalysis();setScope([1,2,3,4,5,9,10],1);void 0")
    wait("""el('dialog details[aria-label="冻结论文编号"] p')?.textContent==='6、7、8'""")
    js("confirmBatch();void 0")
    wait("el('dialog.rs-analysis[open]')?.textContent.includes('已提交后台任务')")
    js("""closeAnalysis();navigate('/desktop/tasks');
        window.runRow=()=>[...doc().querySelectorAll('tr')].find(r=>r.textContent.includes('研究任务 #4'));
        window.runButton=text=>[...(runRow()?.querySelectorAll('button')||[])].find(b=>b.textContent===text);void 0""")
    wait("runButton('暂停')!==undefined",25)
    deadline=time.monotonic()+14
    while len(invocations)<3 and time.monotonic()<deadline:
        time.sleep(.15)
    assert len(invocations)==3
    js("runButton('暂停').click();void 0")
    wait("runButton('继续')!==undefined")
    shot("stage2-paused-task")
    js("runButton('撤销授权').click();void 0")
    wait("runRow()?.querySelector('[data-status=cancelled]')!==null && runRow()!==undefined")
    js("const container=runRow().closest('details');if(container)container.open=true;void 0")
    release_reply.set()
    time.sleep(3)
    with db.connect(root) as c:
        assert [r[0] for r in c.execute("SELECT state FROM research_items WHERE run=4 ORDER BY paper")]==["revoked","cancelled","cancelled"]
        assert c.execute("SELECT count(*) FROM research_calls WHERE run=4").fetchone()[0]==1
        assert not c.execute("SELECT 1 FROM research_links WHERE paper>1").fetchone()
    assert len(invocations)==3 and not searches
    shot("stage2-revoked-task")
    assert js("Boolean(runButton('删除'))")
    js("runButton('删除').click();void 0")
    wait("el('#remove-dialog')?.open===true")
    js("tap('#remove-confirm');void 0")
    wait("runRow()===undefined")
    js("tap('#task-deleted');void 0")
    wait("runButton('恢复')!==undefined")
    js("runButton('恢复').click();void 0")
    wait("runRow()===undefined")
    js("tap('#task-current');void 0")
    wait("runRow()?.querySelector('[data-status=cancelled]')!==null && runRow()!==undefined")
    js("const container=runRow().closest('details');if(container)container.open=true;void 0")
    assert len(invocations)==3 and not searches
    shot("stage2-restored-task")
    print("C07 native first request paused then revoked in flight; later two blocked; count preserved. M1 S0",base,flush=True)


def verify_stage2_wire():
    from dataclasses import replace
    from app import research
    from app.model_connections import ModelBinding
    from app.research_review import analyze,pending

    approved="这是作者批准用于测试的摘要。"*6
    with db.connect(root) as c:
        for index in range(2,8):
            research.publish(c,research.nodes(c),{"rows":[{"path":[f"合成历史领域 {index}"]}]})
        samples={2:"长题名 · "+"供应链韧性与风险管理"*20,3:None,4:"歧义组 · 合成论文",5:"错父组 · 合成论文",
                 6:"人工清空组 · 合成论文",7:"旧版本组 · 供应链韧性",8:"费率更新组 · 合成论文"}
        c.executemany("UPDATE papers SET title=?,author_keywords_json='[]' WHERE id=?",[(title,pid) for pid,title in samples.items()])
        c.execute("UPDATE source_units SET original_text='' WHERE paper_id=3 AND kind='abstract'")
        c.execute("UPDATE research_state SET metadata=? WHERE paper=2",(db.dump({"abstract":approved}),))
        analyze(c,[7],research.nodes(c),7)
        old_suggestion,=pending(c,7)
    scope_controls()

    def quote(papers,abstract=False):
        ignored=sorted(set(range(1,11))-set(papers))
        js(f"setScope({ignored},1,{str(abstract).lower()});void 0")
        expected="、".join(map(str,papers))
        wait("el('dialog.rs-analysis[open] details p')?.textContent==="+json.dumps(expected))

    def confirm():
        js("confirmBatch();void 0")
        wait("el('dialog.rs-analysis[open]')?.textContent.includes('已提交后台任务')")
        js("closeAnalysis();void 0")

    quote([2,3],True)
    assert js("el('dialog.rs-analysis[open] pre').textContent.includes('缺少题录')") and not invocations
    shot("stage2-abstract-approved")
    confirm()
    wait_research_item(2,"saved")
    assert len(invocations)==1 and invocations[0][0]["title"]==samples[2] and invocations[0][0]["abstract"]==approved
    js("navigate('/desktop');window.beforeReload=doc();doc().defaultView.location.reload();void 0")
    wait("""doc()!==window.beforeReload && (()=>{const row=el('tr[data-paper="3"]');return row?(row.click(),true):false})()""")
    wait("el('#rs-proposals input[aria-label=\"题名\"]')!==null")
    js("""el('#rs-proposals').parentNode.open=true;el('#rs-proposals details').open=true;
        el('#rs-proposals input[aria-label="题名"]').value='补录组 · 合成题名';
        press('#rs-proposals button','仅保存补充内容');void 0""")
    deadline=time.monotonic()+12
    while time.monotonic()<deadline:
        with db.connect(root) as c:
            saved=json.loads(c.execute("SELECT metadata FROM research_state WHERE paper=3").fetchone()[0])
        if saved.get("title")=="补录组 · 合成题名":
            break
        time.sleep(.15)
    assert saved.get("title")=="补录组 · 合成题名"
    shot("stage2-metadata-saved")
    js("navigate('/desktop/research');void 0")
    quote([3])
    confirm()
    wait_research_item(3,"saved")
    assert len(invocations)==2 and "abstract" not in invocations[1][0]
    print("B06 native approved author abstract and long title; missing blocked; saved supplement then resent. M2 S0",base,flush=True)

    quote([4,5]);confirm();wait_research_item(4,"saved");wait_research_item(5,"invalid")
    js("tap('#rs-audit');void 0")
    wait("el('#rs-review')?.textContent.includes('歧义组') && el('#rs-review').textContent.includes('有歧义')")
    shot("stage2-ambiguous")
    js("navigate('/desktop/tasks');void 0")
    wait("doc().body.textContent.includes('模型返回未通过分类校验')")
    shot("stage2-invalid-parent")
    assert len(invocations)==4
    print("B07 native model ambiguity pending and cross-parent invalid surfaced on task. M2 S0",base,flush=True)

    js("navigate('/desktop/research');void 0")
    quote([6]);confirm();wait_research_item(6,"sending")
    js("navigate('/desktop');void 0")
    wait("el('tr[data-paper=\"6\"]')!==null")
    js("tap('tr[data-paper=\"6\"]');void 0")
    wait("el('#detail-title')?.textContent.includes('人工清空组') && [...doc().querySelectorAll('#rs-links button')].some(b=>b.textContent==='保持未分类')")
    js("press('#rs-links button','保持未分类');void 0")
    wait("el('#rs-links')?.textContent.includes('解除保护')")
    release_reply.set()
    wait_research_item(6,"stale")
    shot("stage2-manual-clear")
    assert len(invocations)==5
    print("B08 native manual clear while in flight retained, late response stale. M1 S0",base,flush=True)

    release_reply.clear()
    js("navigate('/desktop/research');void 0")
    quote([7]);confirm();wait_research_item(7,"sending")
    js("""doc().defaultView.confirm=()=>true;
        const outline=el('#rs-outline');outline.value='人工发布的版本八合成领域';
        outline.dispatchEvent(new Event('input'));tap('#rs-preview');void 0""")
    wait("el('#rs-publish')?.hidden===false && el('#rs-rows input:checked')!==null")
    js("tap('#rs-publish');void 0")
    wait("el('#rs-version')?.textContent.includes('v8')")
    release_reply.set()
    wait_research_item(7,"stale")
    with db.connect(root) as c:
        assert c.execute("SELECT status FROM research_suggestions WHERE paper=7 AND version=7").fetchone()[0]=="stale"
        assert not c.execute("SELECT 1 FROM research_links WHERE paper=7").fetchone()
    js("""window.oldReviewStatus=null;
        (async()=>{const frame=doc().defaultView, response=await frame.fetch('/api/v1/research');
            const {session}=await response.json();
            const attempt=await frame.fetch('/api/v1/research',{method:'POST',headers:{'Content-Type':'application/json'},
                body:JSON.stringify({session,version:7,action:'review-freeze',decision:'accept',items:["""
       +db.dump(old_suggestion)+""" ]})});window.oldReviewStatus=attempt.status})();void 0""")
    wait("window.oldReviewStatus===409")
    shot("stage2-scheme-v8")
    assert len(invocations)==6
    print("B09 native v7 in-flight then v8 publish; answer and prior suggestion stale. M1 S0",base,flush=True)

    quote([8])
    gateway,=gateways
    binding,rate=next(iter(gateway.rates.items()))
    gateway.rates[binding]=replace(rate,revision="synthetic-updated")
    js("confirmBatch();void 0")
    wait("el('#notice')?.textContent.includes('费率已变化')")
    assert len(invocations)==6 and not searches
    shot("stage2-quote-rate-changed")
    gateway.rates[binding]=rate
    original=profile.connections.role_choices()["primary"]
    alternate=ModelBinding(connection_id=second_connection,version=1,model="gpt-5-mini")
    quote([8])
    profile.connections.select_role("primary",alternate)
    js("confirmBatch();void 0")
    wait("el('#notice')?.textContent.includes('主模型连接已变化')")
    shot("stage2-quote-binding-changed")
    profile.connections.select_role("primary",original)
    ready_to_prepare=threading.Event()
    prepare=gateway.prepare
    gateway.prepare=lambda run:prepare(run) if ready_to_prepare.is_set() else None
    quote([8]);confirm()
    profile.connections.select_role("primary",alternate)
    profile.connections.set_credential(original.connection_id,original.version,key="",clear=True)
    ready_to_prepare.set()
    js("navigate('/desktop/tasks');void 0")
    wait("doc().body.textContent.includes('模型不可用，请重新绑定')")
    assert len(invocations)==6
    shot("stage2-original-binding-paused")
    profile.connections.set_credential(original.connection_id,original.version,key="fixture",clear=False)
    js("""window.pausedRow=()=>[...doc().querySelectorAll('tr')].find(row=>row.textContent.includes('模型不可用，请重新绑定'));
        [...pausedRow().querySelectorAll('button')].find(b=>b.textContent==='继续').click();void 0""")
    wait_research_item(8,"saved")
    assert len(invocations)==7 and wire_models[-1]==original.model and not searches
    with db.connect(root) as c:
        assert not c.execute("SELECT 1 FROM research_links WHERE paper>1").fetchone()
    print("C02 native stale rate and stale connection rejected; confirmed snapshot paused without key, resumed original model. M1 S0",base,flush=True)


def open_reference_panel():
    js("""window.press=(selector,text)=>[...doc().querySelectorAll(selector)].find(b=>b.textContent===text).click();
          navigate('/desktop/research');void 0""")
    wait("typeof el('#rs-discover')?.onclick==='function'")
    js("tap('#rs-discover');void 0")
    wait("el('#rs-evidence input[aria-label=\"公开领域词\"]')!==null")


def authorize_reference_search():
    js("""const query=el('#rs-evidence input[aria-label="公开领域词"]');query.value='synthetic review';
        query.dispatchEvent(new Event('input'));el('#rs-evidence input[type=checkbox]').click();
        press('#rs-evidence button','预览检索范围');void 0""")
    wait("el('#rs-evidence [aria-label=\"检索预览\"] button')!==null")
    assert not searches and not invocations
    js("press('#rs-evidence button','仅确认这一次检索');void 0")
    wait("el('#rs-evidence .review-row input:not([disabled])')!==null")
    assert len(searches)==1 and not invocations


def verify_reference_sources():
    if stage3_reference=="empty":
        service,=discoveries
        js("""el('#rs-evidence input[aria-label="公开领域词"]').value='synthetic review';
            press('#rs-evidence button','预览检索范围');void 0""")
        wait("el('#rs-evidence p[role=status]')?.textContent.includes('请明确确认')")
        service.offline=True
        js("el('#rs-evidence input[type=checkbox]').click();press('#rs-evidence button','预览检索范围');void 0")
        wait("el('#rs-evidence [aria-label=\"检索预览\"]')?.textContent.includes('来源暂未启用')")
        assert not searches and not invocations
        shot("stage3-offline-source")
        service.offline=False
        js("press('#rs-evidence button','预览检索范围');void 0")
        wait("el('#rs-evidence [aria-label=\"检索预览\"] button')!==null")
        js("press('#rs-evidence button','仅确认这一次检索');void 0")
        wait("el('#rs-evidence .review-row input[disabled]')!==null")
        assert js("el('#rs-evidence [data-reference-draft]')===null")
        assert len(searches)==1 and not invocations
        shot("stage3-empty-no-model")
        print("D05 native unconfirmed and offline M0 S0, authorized empty M0 S1",base,flush=True)
        return

    authorize_reference_search()
    js("""el('#rs-evidence select[aria-label="来源"]').value='openalex';
        press('#rs-evidence button','预览检索范围');void 0""")
    wait("el('#rs-evidence [aria-label=\"检索预览\"] button')!==null")
    js("press('#rs-evidence button','仅确认这一次检索');void 0")
    wait("doc().querySelectorAll('#rs-evidence .review-row input:not([disabled])').length===2")
    js("""doc().querySelectorAll('#rs-evidence .review-row input').forEach(pick=>pick.click());
        el('#rs-evidence input[aria-label="模型单次最高微单位"]').value=20000;
        press('#rs-evidence button','预览模型输入');void 0""")
    wait("el('#rs-evidence [aria-label=\"模型预览\"] pre')!==null")
    assert js("JSON.parse(el('#rs-evidence [aria-label=\"模型预览\"] pre').textContent).records.length===2")
    assert len(searches)==2 and not invocations
    shot("stage3-dual-source-dedup")
    print("D02 native two approved sources deduplicated; preprint retained. M0 S2",base,flush=True)


def verify_stage3_reference():
    import base64
    import zipfile
    from io import BytesIO
    from app import research

    open_reference_panel()
    if stage3_reference in ("sources","empty"):
        verify_reference_sources()
        return
    if restart:
        wait("el('#rs-evidence')?.textContent.includes('来源限流') && el('#rs-evidence [data-reference-draft]')!==null")
        js("press('#rs-evidence button','查看缓存');void 0")
        assert not searches and not invocations
        shot("stage3-restart-cache")
        print("Stage 3 restart preserved success, rate limit and draft. M0 S0",base,flush=True)
        return

    authorize_reference_search()
    shot("stage3-approved-search")
    js("""el('#rs-evidence .review-row input').click();el('#rs-evidence input[aria-label="模型单次最高微单位"]').value=20000;
        press('#rs-evidence button','预览模型输入');void 0""")
    wait("el('#rs-evidence [aria-label=\"模型预览\"] pre')?.textContent.includes('合成题录摘要')")
    assert not invocations and js("!el('#rs-evidence [aria-label=\"模型预览\"] pre').textContent.includes('PRIVATE_')")
    shot("stage3-model-preview")
    js("press('#rs-evidence button','确认生成参考草稿');void 0")
    if stage3_reference=="invalid":
        wait("el('#rs-evidence p[role=status]')?.textContent.includes('返回无法核实')")
        assert len(searches)==len(invocations)==1
        assert js("el('#rs-evidence [data-reference-draft]')===null")
        shot("stage3-representative-rejected")
        package=BytesIO()
        with zipfile.ZipFile(package,"w") as workbook:
            workbook.writestr("_rels/.rels",'<Relationship TargetMode="External" Target="https://never-follow.invalid/"/>')
        fixture_xlsx=json.dumps(base64.b64encode(package.getvalue()).decode("ascii"))
        js("""const frame=doc().defaultView,transfer=new frame.DataTransfer();
            const bytes=Uint8Array.from(atob("""+fixture_xlsx+"""),letter=>letter.charCodeAt(0));
            transfer.items.add(new frame.File([bytes],'inert.xlsx'));
            el('#rs-file').files=transfer.files;el('#rs-file').dispatchEvent(new frame.Event('change'));
            tap('#rs-preview');void 0""")
        wait("el('#notice')?.dataset.error==='true' && el('#notice').textContent.length>0")
        assert len(searches)==len(invocations)==1
        with db.connect(root) as c:
            assert c.execute("SELECT max(id) FROM research_versions").fetchone()[0]==1
        shot("stage3-inert-xlsx")
        print("D03/D06 native rejected representative fields and workbook external relationships. M1 S1",base,flush=True)
        return

    wait("el('#rs-evidence [data-reference-draft]')?.open===true")
    assert not js("el('#rs-evidence').textContent.includes('代表作')")
    shot("stage3-three-level-draft")
    js("press('#rs-evidence button','编辑草稿');void 0")
    wait("el('#rs-evidence textarea[aria-label=\"草稿路径\"]')!==null")
    js("""const rows=el('#rs-evidence textarea[aria-label="草稿路径"]');
        rows.value=rows.value.replace('模拟定义','人工修订定义');press('#rs-evidence button','保存草稿');void 0""")
    wait("el('#rs-evidence [data-reference-draft]')?.textContent.includes('人工修订定义')")
    js("""const frame=doc().defaultView,click=frame.HTMLAnchorElement.prototype.click;
        frame.HTMLAnchorElement.prototype.click=function(){
            if(this.download.startsWith('参考体系草稿'))frame.fetch(this.href).then(reply=>reply.json()).then(data=>{window.referenceExport=data});
            else click.call(this);
        };
        press('#rs-evidence button','导出草稿 JSON');void 0""")
    wait("window.referenceExport?.rows.length===3")
    exported=js("window.referenceExport")
    assert set(exported)=={"schema","rows"} and exported["rows"][0]["attrs"]=={"定义":"人工修订定义"}
    (base/"stage3-draft-export.json").write_text(db.dump(exported),encoding="utf8")
    js("""const draft=el('#rs-evidence [data-reference-draft]'),checks=draft.querySelectorAll('input[type=checkbox]');
        checks[1].click();press('#rs-evidence button','预览所选发布项');void 0""")
    wait("el('#rs-evidence p[role=status]')?.textContent.includes('请同时选择所需父级')")
    js("""el('#rs-evidence [data-reference-draft] input[type=checkbox]').click();
        press('#rs-evidence button','预览所选发布项');void 0""")
    wait("el('#rs-publish')?.hidden===false && doc().querySelectorAll('#rs-rows input:checked').length===2")
    shot("stage3-selected-publish-preview")
    js("""doc().defaultView.confirm=()=>true;tap('#rs-publish');void 0""")
    wait("el('#rs-version')?.textContent.includes('v2')")
    with db.connect(root) as c:
        tree=research.nodes(c)
        assert any(item["name"]=="参考用合成领域" and item["attrs"]["定义"]=="人工修订定义" for item in tree.values())
        assert any(item["name"]=="跨域恢复" for item in tree.values()) and not any(item["name"]=="多主体协调" for item in tree.values())
        assert not c.execute("SELECT 1 FROM research_links WHERE paper>1").fetchone()
    shot("stage3-partial-published")
    if js("el('#rs-evidence').hidden"):
        js("tap('#rs-discover');void 0")
    wait("el('#rs-evidence input[aria-label=\"公开领域词\"]')!==null")
    js("""el('#rs-evidence input[aria-label="公开领域词"]').value='synthetic review';
        el('#rs-evidence input[type=checkbox]').checked=true;el('#rs-evidence select[aria-label="来源"]').value='openalex';
        press('#rs-evidence button','预览检索范围');void 0""")
    wait("el('#rs-evidence [aria-label=\"检索预览\"] button')!==null")
    js("press('#rs-evidence button','仅确认这一次检索');void 0")
    wait("el('#rs-evidence')?.textContent.includes('最早重试时间')")
    shot("stage3-rate-limit-preserved")
    assert len(invocations)==1 and len(searches)==2
    print("D01/D04/R14 native approvals, editable three-level draft, selected publish, and independent rate limit. M1 S2",base,flush=True)


def verify_stage4_personal():
    from app import research

    js("""window.press=(selector,text)=>[...doc().querySelectorAll(selector)].find(b=>b.textContent===text).click();
        window.treeButton=name=>[...doc().querySelectorAll('#subjects button')].find(button=>button.title.split(' › ').at(-1)===name);
        navigate('/desktop');void 0""")
    wait("el('#library-rows tr')!==null && treeButton('供应链网络')!==undefined")
    if restart:
        assert js("el('#subjects details:first-child summary button')?.title==='运营管理'")
        with db.connect(root) as c:
            assert tuple(c.execute("SELECT months,due FROM research_preferences").fetchone())==(0,None)
        assert not invocations and not searches
        shot("stage4-local-preferences-restart")
        print("Stage 4 manual order and disabled reminder across restart. M0 S0",base,flush=True)
        return

    with db.connect(root) as c:
        tree=research.nodes(c)
        research.assign(c,tree,1,4,{"rev":0,"links":[]})
        old,new=[next(key for key,node in tree.items() if node["name"]==name) for name in ("供应链网络","供应链韧性")]
        assert c.execute("SELECT months FROM research_preferences").fetchone()[0]==3
    js("""const frame=doc().defaultView;frame.confirm=message=>{window.lastConfirm=message;return true};
        const refresh=frame.refreshLibrary;window.personalRefresh=0;
        frame.refreshLibrary=async(...args)=>{await refresh(...args);window.personalRefresh++};
        window.dragPaper=(id,name,shiftKey=false)=>{
            const view=doc().defaultView, dataTransfer=new view.DataTransfer(), target=treeButton(name);
            const event=type=>new view.DragEvent(type,{bubbles:true,cancelable:true,dataTransfer,shiftKey});
            el(`tr[data-paper="${id}"]`).dispatchEvent(event('dragstart'));
            target.dispatchEvent(event('dragover'));target.dispatchEvent(event('drop'));
        };dragPaper(2,'供应链网络');void 0""")
    wait("el('#notice')?.textContent.includes('已处理 1 篇') && el('#notice button')!==null && window.personalRefresh>=1")
    shot("stage4-single-drop")
    js("press('#notice button','撤销本次归属调整');void 0")
    wait("el('#notice')?.textContent.includes('已撤销 1 篇') && window.personalRefresh>=2")
    with db.connect(root) as c:
        assert not research.state(c,2,tree)["links"]
    shot("stage4-drag-undo")
    js("""for(const id of [2,3,4])el(`tr[data-paper="${id}"] input[type=checkbox]`).click();
        dragPaper(2,'供应链网络');void 0""")
    wait("el('#notice')?.textContent.includes('已处理 2 篇 · 跳过 1 篇 · #4') && window.lastConfirm.includes('受保护 1') && window.personalRefresh>=3")
    shot("stage4-batch-protected")
    js("""for(const id of [2,3,4])el(`tr[data-paper="${id}"] input:checked`)?.click();
        dragPaper(2,'供应链韧性',true);void 0""")
    wait("el('#notice')?.textContent.includes('已处理 1 篇') && window.personalRefresh>=4")
    with db.connect(root) as c:
        assert {link["topic"]:link["role"] for link in research.state(c,2,tree)["links"]}=={old:"related",new:"core"}
        assert research.state(c,4,tree)["mode"]=="cleared"
    shot("stage4-shift-replaces-core")
    js("dragPaper(5,'运营管理');void 0")
    wait("el('dialog[aria-label=\"选择归属主题\"]')?.open===true")
    js("press('dialog[aria-label=\"选择归属主题\"] button','取消');void 0")
    wait("el('dialog[aria-label=\"选择归属主题\"]')===null")
    with db.connect(root) as c:
        assert not research.state(c,5,tree)["links"]
    js("""const frame=doc().defaultView;
        treeButton('运营管理').dispatchEvent(new frame.MouseEvent('contextmenu',{bubbles:true,cancelable:true}));
        press('dialog[aria-label="主题操作"] button','固定到同级首位');void 0""")
    wait("el('#subjects details:first-child summary button')?.title==='运营管理'")
    js("treeButton('运营管理').focus();void 0")
    key("F10",121,8)
    wait("el('dialog[aria-label=\"主题操作\"]')?.open===true")
    key("Escape",27)
    wait("el('dialog[aria-label=\"主题操作\"]')===null && doc().activeElement===treeButton('运营管理')")
    js("""window.sortTree=value=>{
        const sort=el('#rs-filters select[aria-label="主题顺序"]');
        sort.value=value;sort.dispatchEvent(new Event('change'));
    };sortTree('count');void 0""")
    wait("el('#rs-filters select[aria-label=\"主题顺序\"]')?.value==='count' && el('#subjects details:first-child summary button')?.title==='供应链管理'")
    shot("stage4-count-order")
    js("sortTree('manual');void 0")
    wait("el('#subjects details:first-child summary button')?.title==='运营管理'")
    js("""treeButton('管理研究').click();void 0""")
    wait("treeButton('管理研究')?.getAttribute('aria-pressed')==='true'")
    js("""const view=doc().defaultView;
        treeButton('供应链网络').dispatchEvent(new view.MouseEvent('click',{bubbles:true,ctrlKey:true}));void 0""")
    wait("treeButton('管理研究')?.getAttribute('aria-pressed')==='true' && treeButton('供应链网络')?.getAttribute('aria-pressed')==='true'")
    shot("stage4-ctrl-order")
    js("tap('#rs-reset');void 0")
    wait("el('tr[data-paper=\"1\"]')!==null")
    js("tap('tr[data-paper=\"1\"]');void 0")
    wait("[...doc().querySelectorAll('#rs-links button')].some(b=>b.textContent==='核实并设为案例')")
    js("press('#rs-links button','核实并设为案例');void 0")
    wait("el('#notice')?.textContent.includes('案例仅用于本库匹配')")
    js("navigate('/desktop/research');void 0")
    wait("typeof el('#rs-insights')?.onclick==='function'")
    js("tap('#rs-insights');void 0")
    wait("[...doc().querySelectorAll('#rs-overview summary')].some(s=>s.textContent==='人工案例 · 1')")
    js("""[...doc().querySelectorAll('#rs-overview details')].find(d=>d.firstChild.textContent==='人工案例 · 1').open=true;
        press('#rs-overview button','停用');void 0""")
    wait("[...doc().querySelectorAll('#rs-overview button')].some(b=>b.textContent==='启用')")
    js("press('#rs-overview button','移出案例');void 0")
    wait("el('#rs-overview')?.textContent.includes('人工案例 · 0')")
    js("press('#rs-overview button','关闭提醒');void 0")
    wait("el('#rs-overview')?.textContent.includes('未设置提醒')")
    shot("stage4-case-and-reminder")
    js("navigate('/desktop');void 0")
    wait("el('#rs-links .rs-group button')!==null")
    js("press('#rs-links .rs-group button','＋ 细分词');void 0")
    wait("el('dialog[aria-label=\"添加细分词\"]')?.open===true")
    js("""el('input[aria-label="新细分词名称"]').value='本库人工新增细分词';
        press('dialog[aria-label="添加细分词"] button','创建并添加细分词');void 0""")
    wait("el('#rs-links')?.textContent.includes('本库人工新增细分词')")
    shot("stage4-term-editor")
    assert not invocations and not searches
    print("Stage 4 desktop single/multi/Shift drop, undo/protection, manual order, Ctrl, case, reminders and term. M0 S0",base,flush=True)


def verify_stage4_mixed():
    from app import research, research_review

    wait("el('tr[data-paper=\"1\"]')!==null")
    js("""window.press=(selector,text)=>[...doc().querySelectorAll(selector)].find(b=>b.textContent===text).click();
        window.ids=()=>[...doc().querySelectorAll('#library-rows tr')].map(row=>Number(row.dataset.paper)).sort((a,b)=>a-b);
        tap('tr[data-paper="1"]');void 0""")
    wait("[...doc().querySelectorAll('#rs-links button')].some(b=>b.textContent==='核实并设为案例')")
    js("press('#rs-links button','核实并设为案例');void 0")
    wait("el('#notice')?.textContent.includes('案例仅用于本库匹配')")
    with db.connect(root) as c:
        assert [tuple(row) for row in c.execute("SELECT paper,enabled FROM research_examples ORDER BY paper")]==[(1,1),(2,1)]
        assert c.execute("SELECT status FROM research_suggestions WHERE fingerprint='old-ai'").fetchone()[0]=="stale"
        tree=research.nodes(c)
        topic=next(key for key,n in tree.items() if n["name"]=="网络稳定性")
        for pid in (7,8):
            paper,_=research_review.source(c,pid)
            research_review.record(c,paper,"personal-"+str(pid),
                {"links":[{"topic":topic,"role":"core","terms":[]}],"case_source":1},"case",1)
        review=next(item for item in research_review.pending(c) if item["paper"]==7)
    assert research_review.review(root,dict(version=1,items=[review],decision="accept",token="case-reviewed"))["applied"]==[7]
    js("navigate('/desktop/research');void 0")
    wait("typeof el('#rs-insights')?.onclick==='function'")
    js("tap('#rs-insights');void 0")
    wait("el('#rs-overview')?.textContent.includes('人工 3　自动 1')")
    js("""window.cases=()=>[...doc().querySelectorAll('#rs-overview details')].find(d=>d.firstChild.textContent.startsWith('人工案例'));
        cases().open=true;void 0""")
    assert js("[...cases().querySelectorAll('.review-row')].some(row=>row.textContent.includes('已失效')&&row.querySelector('button').disabled)")
    shot("stage4-mixed-cases")
    js("press('#rs-overview button','停用');void 0")
    wait("cases().querySelector('button')?.textContent==='启用'")
    js("cases().open=true;press('#rs-overview button','移出案例');void 0")
    wait("cases()?.firstChild.textContent==='人工案例 · 1'")
    with db.connect(root) as c:
        assert [row[0] for row in c.execute("SELECT paper FROM research_examples")]==[2]
        assert not c.execute("SELECT 1 FROM research_suggestions WHERE fingerprint='personal-8'").fetchone()
        assert c.execute("SELECT d.paper FROM research_decisions d JOIN research_suggestions s ON s.id=d.suggestion "
                         "WHERE s.fingerprint='personal-7'").fetchone()[0]==7
        assert not c.execute("SELECT 1 FROM research_calls").fetchone()
    for title,expected in (("已拒绝 1","[5]"),("待确认 1","[6]"),("2024 · 自动 1","[2]")):
        js(f"press('#rs-overview button','{title}');void 0")
        wait(f"JSON.stringify(ids())==='{expected}'")
        js("navigate('/desktop/research');void 0")
        wait("el('#rs-overview details')!==null")
    assert not invocations and not searches
    print("E01/E03 mixed migrated database, historical AI, batch acceptance, accepted case history, refusal/pending/year drilldown M0 S0",base,flush=True)


def verify_stage4_legacy():
    from app import research
    wait("el('tr[data-paper=\"2\"]')!==null")
    js("""window.press=(selector,text)=>[...doc().querySelectorAll(selector)].find(b=>b.textContent===text).click();
        doc().defaultView.confirm=()=>true;tap('tr[data-paper="2"]');void 0""")
    wait("el('#rs-links')?.textContent.includes('自动归类 · 请人工核查')")
    js("press('#rs-links button','保持未分类');void 0")
    wait("el('#rs-links')?.textContent.includes('解除保护')")
    js("navigate('/desktop/research');void 0")
    wait("typeof el('#rs-audit')?.onclick==='function'")
    js("doc().defaultView.confirm=()=>true;tap('#rs-audit');void 0")
    wait("[...doc().querySelectorAll('#rs-review button')].some(b=>b.textContent==='撤销最近一批')")
    js("press('#rs-review button','撤销最近一批');void 0")
    wait("el('#rs-review')?.textContent.includes('有新的人工编辑')||el('#notice')?.textContent.includes('有新的人工编辑')")
    with db.connect(root) as c:
        state=research.state(c,2)
        assert state["mode"]=="cleared" and not state["automatic"] and not state["links"]
        assert tuple(c.execute("SELECT state,reserve FROM research_calls WHERE id='legacy-call'").fetchone())==("unknown",20000)
        assert c.execute("SELECT count(*) FROM research_calls").fetchone()[0]==1
        assert c.execute("SELECT undone FROM research_reviews WHERE action='auto'").fetchone()[0]==1
    shot("stage4-historical-undo")
    assert not invocations and not searches
    print("E07 native restored 018 backup, manual clear, conditional old batch undo, retained unknown fee M0 S0",base,flush=True)


def verify_stage4_history():
    from app import research

    with db.connect(root) as c:
        tree=research.nodes(c)
        research.publish(c,tree,{"rows":[{"path":["供应链管理","安全恢复父级"],"attrs":{"定义":"旧定义","研究边界":"旧边界"}},
            {"path":["供应链管理","保留人工引用"]},{"path":["供应链管理","旧路径重定向"]}]})
        tree=research.nodes(c)
        first,second=[node["id"] for node in tree.values() if node["level"]==0]
        safe,blocked=[next(node["id"] for node in tree.values() if node["name"]==name) for name in ("安全恢复父级","保留人工引用")]
        redirected=next(node["id"] for node in tree.values() if node["name"]=="旧路径重定向")
        research.reorder(c,tree,{"anchor":second,"before":[first,second],"order":[second,first],"version":2})
        c.execute("UPDATE research_nodes SET parent=? WHERE id IN (?,?)",(second,safe,blocked))
        research.publish(c,tree,{"changes":[tree[safe]|{"attrs":{"定义":"新定义","研究边界":"保留新边界"}},tree[redirected]|{"active":False}]})
        c.execute("INSERT INTO research_redirects VALUES(?,?,3)",(redirected,blocked))
        tree=research.nodes(c)
        research.assign(c,tree,3,2,{"rev":0,"links":[{"topic":blocked,"role":"core"}]})
        research.reorder(c,tree,{"anchor":first,"before":[second,first],"order":[first,second],"version":3})
    js("navigate('/desktop/research');void 0")
    wait("el('#rs-version')?.textContent.includes('v3')")
    js("""const input=el('#rs-outline');input.value='独立草稿应保留';
        input.dispatchEvent(new Event('input'));navigate('/desktop');void 0""")
    wait("el('#library-rows')!==null")
    js("navigate('/desktop/research');void 0")
    wait("el('#rs-outline')?.value==='独立草稿应保留'")
    js("""const frame=doc().defaultView,dt=new frame.DataTransfer();frame.confirm=()=>true;
        window.press=(selector,text)=>[...doc().querySelectorAll(selector)].find(b=>b.textContent===text).click();
        const buttons=[...doc().querySelectorAll('#rs-tree button')];
        const source=buttons.find(b=>b.title.endsWith('安全恢复父级')), target=buttons.find(b=>b.title==='供应链管理');
        const ev=name=>new frame.DragEvent(name,{bubbles:true,cancelable:true,dataTransfer:dt});
        source.dispatchEvent(ev('dragstart'));target.dispatchEvent(ev('dragover'));target.dispatchEvent(ev('drop'));void 0""")
    wait("el('#rs-attrs')?.textContent.includes('原路径停用') && el('#rs-version').textContent.includes('v3')")
    shot("stage4-cross-parent-preview")
    js("tap('#rs-insights');void 0")
    wait("[...doc().querySelectorAll('#rs-overview button')].some(button=>button.textContent.startsWith('对比 v2 '))")
    js("""const history=[...doc().querySelectorAll('#rs-overview details')].find(d=>d.firstChild.textContent.startsWith('体系更新与恢复'));
        history.open=true;[...history.querySelectorAll('button')].find(b=>b.textContent.startsWith('对比 v2 ')).click();void 0""")
    wait("el('#rs-overview')?.textContent.includes('节点有正式引用') && el('#rs-overview').textContent.includes('手动顺序')")
    assert js("[...el('#rs-overview').querySelectorAll('label')].some(l=>l.textContent.includes('历史路径已重定向')&&l.querySelector('input').disabled)")
    js("""const labels=[...doc().querySelectorAll('#rs-overview label')];
        for(const label of labels){const control=label.querySelector('input');
            if(!control.disabled&&!label.textContent.includes('研究边界'))control.click()};void 0""")
    shot("stage4-selective-history-preview")
    js("press('#rs-overview button','发布选中的历史值为新版本');void 0")
    wait("el('#rs-version')?.textContent.includes('v4')")
    wait("el('#rs-outline')?.value==='独立草稿应保留' && el('#rs-publish').hidden")
    with db.connect(root) as c:
        current=research.nodes(c)
        assert current[safe]["parent"]==first and current[blocked]["parent"]==second
        assert current[safe]["attrs"]=={"定义":"旧定义","研究边界":"保留新边界"}
        assert not current[redirected]["active"]
        assert c.execute("SELECT target FROM research_redirects WHERE source=?",(redirected,)).fetchone()[0]==blocked
        assert research.tree_order(c)=={second:0,first:1}
        assert research.state(c,2,current)["links"][0]["topic"]==blocked
        assert not c.execute("SELECT 1 FROM research_calls").fetchone()
    shot("stage4-history-v4")
    pdf=root/"pdfs/2.pdf"
    digest=hashlib.sha256(pdf.read_bytes()).hexdigest()
    js("""doc().defaultView.confirm=()=>true;
        [...el('#rs-tree').querySelectorAll('button')].find(b=>b.title.endsWith('保留人工引用')).click();
        const operation=el('#rs-attrs select[aria-label="结构变更"]');
        operation.value='retire';operation.dispatchEvent(new Event('change'));void 0""")
    js("press('#rs-attrs button','预览影响');void 0")
    wait("el('#rs-attrs')?.textContent.includes('1 篇论文') && el('#rs-version').textContent.includes('v4')")
    shot("stage4-retirement-keeps-reference")
    js("press('#rs-attrs button','确认结构变更');void 0")
    wait("el('#rs-version')?.textContent.includes('v5')")
    with db.connect(root) as c:
        assert not research.nodes(c)[blocked]["active"]
        assert research.state(c,2)["links"][0]["topic"]==blocked
        assert c.execute("SELECT count(*) FROM papers").fetchone()[0]==10
    assert hashlib.sha256(pdf.read_bytes()).hexdigest()==digest
    assert not invocations and not searches
    print("E05/R17 selective fields, redirect conflict, draft reload and retire without deleting referenced paper or PDF. M0 S0",base,flush=True)


def verify_stage4_terms():
    from app import organization,research

    long_names=("长期供应链冲击监测与恢复能力跟踪以及跨领域协同路径识别",
                "LongTermRecoveryDuringDisruptionAcrossInternationalNetworksAndSuppliers")
    with db.connect(root) as c:
        tree=research.nodes(c)
        paths=[["供应链管理","供应链网络","网络稳定性"],["运营管理","管理研究","供应链韧性"]]
        research.publish(c,tree,{"rows":[{"path":paths[0]+[name]} for name in ("检索演示第一词","检索演示第二词")]
            +[{"path":path+[name]} for path in paths for name in long_names]})
        tree=research.nodes(c)
        state=research.state(c,1,tree)
        research.assign(c,tree,2,1,{"rev":state["rev"],"links":[
            {"topic":link["topic"],"role":link["role"],"terms":link["terms"]+[
                key for key,n in tree.items() if n["parent"]==link["topic"] and n["name"] in long_names]}
            for link in state["links"]]})
        organization.replace_tags(c,1,["保留自由标签"],"user")
    wait("el('tr[data-paper=\"1\"]')!==null")
    js("doc().defaultView.refreshLibrary();void 0")
    js("""window.press=(selector,text)=>[...doc().querySelectorAll(selector)].find(b=>b.textContent===text).click();
        tap('tr[data-paper="1"]');void 0""")
    wait("el('#rs-links .rs-group button')!==null")
    window.resize(960,650)
    time.sleep(.5)
    if js("el('#workspace-detail').hidden"):
        js("tap('#toggle-detail')")
    wait("[...doc().querySelectorAll('#rs-links .rs-group')].every(group=>group.textContent.includes('LongTermRecoveryDuringDisruption'))")
    assert js("""doc().documentElement.clientWidth===doc().documentElement.scrollWidth &&
        [...doc().querySelectorAll('#rs-links .rs-group')].length===2 &&
        [...doc().querySelectorAll('#rs-links .rs-group')].every(group=>[...group.querySelectorAll('button.rs-chip')]
            .filter(chip=>chip.textContent.includes('LongTermRecoveryDuring')||chip.textContent.includes('长期供应链冲击')).length===2
            && [...group.querySelectorAll('button.rs-chip')].every(chip=>chip.scrollWidth<=chip.clientWidth))""")
    shot("stage4-long-labels-narrow")
    js("press('#rs-links .rs-group button','＋ 细分词');void 0")
    wait("el('dialog[aria-label=\"添加细分词\"] input[aria-label=\"搜索现有细分词\"]')!==null")
    js("""const dialog=el('dialog[aria-label="添加细分词"]'),field=dialog.querySelector('input[aria-label="搜索现有细分词"]');
        field.value='检索演示';field.dispatchEvent(new Event('input'));
        const checks=dialog.querySelectorAll('input[type=checkbox]');
        if(checks.length!==2)throw Error('期望两条匹配');checks.forEach(check=>check.click());void 0""")
    shot("stage4-term-multiselect")
    key("Enter",13)
    wait("el('#rs-links')?.textContent.includes('检索演示第一词') && el('#rs-links')?.textContent.includes('检索演示第二词')")
    js("press('#rs-links .rs-group button','＋ 细分词');void 0")
    wait("el('dialog[aria-label=\"添加细分词\"]')?.open===true")
    key("Escape",27)
    wait("el('dialog[aria-label=\"添加细分词\"]')===null")
    js("press('#rs-links .rs-chip','检索演示第一词 ×');void 0")
    wait("!el('#rs-links').textContent.includes('检索演示第一词') && el('#rs-links').textContent.includes('检索演示第二词')")
    with db.connect(root) as c:
        tree=research.nodes(c)
        current=research.state(c,1,tree)
        assert [tree[key]["name"] for key in current["excluded"]]==["检索演示第一词"]
        assert sum("恢复" in link["labels"] for link in current["links"])==2
        assert c.execute("SELECT count(*) FROM paper_tags WHERE paper_id=1").fetchone()[0]==1
    shot("stage4-term-removal")
    assert not invocations and not searches
    print("R09 native searchable multi-select, keyboard confirm/cancel, term-only exclusion, other parent and free tag preserved. M0 S0",base,flush=True)


def verify_stage4_filters():
    from app import library,organization,research,research_insights

    with db.connect(root) as c:
        tree=research.nodes(c)
        primary,secondary=[next(key for key,n in tree.items() if n["name"]==name)
                           for name in ("网络稳定性","供应链韧性")]
        tree_state=research.state(c,1,tree)
        research.assign(c,tree,1,1,{"rev":tree_state["rev"],"links":[
            {"topic":link["topic"],"role":link["role"],"terms":[key for key in tree if tree[key]["parent"]==link["topic"]]}
            for link in tree_state["links"]],"facets":{"method":["博弈论"]}})
        for pid in (2,3,4):
            research.assign(c,tree,1,pid,{"rev":0,"links":[{"topic":primary,"role":"core"},{"topic":secondary,"role":"related"}],
                                         "facets":{"method":["博弈论"] if pid!=4 else ["调查"]}})
        c.execute("UPDATE papers SET year=2025 WHERE id IN (1,2,4)")
        c.execute("UPDATE papers SET year=NULL WHERE id=3")
        c.execute("INSERT INTO collections(id,name,normalized_name) VALUES(1,'验收父夹','验收父夹')")
        c.execute("INSERT INTO collections(id,name,normalized_name,parent_id) VALUES(2,'子夹甲','子夹甲',1),(3,'子夹乙','子夹乙',1)")
        c.execute("INSERT INTO collection_papers VALUES(2,1),(3,1),(2,2),(2,3),(2,4)")
        for pid in (1,2,3,4):
            organization.replace_tags(c,pid,["筛选甲"] if pid==2 else ["筛选甲","筛选乙"],"user")
        overview=research_insights.overview(c)
        assert next(row for row in overview["cross"] if set(row["topics"])=={primary,secondary})["count"]==4
        assert any(row==dict(topic=primary,year=None,status="confirmed",count=1) for row in overview["cells"])
    js("""window.press=(selector,text)=>[...doc().querySelectorAll(selector)].find(b=>b.textContent===text).click();
        window.scope=name=>[...doc().querySelectorAll('#collection-tree button')].find(button=>button.textContent.includes(name));
        window.topic=name=>[...doc().querySelectorAll('#subjects button')].find(button=>button.title===name);
        window.setField=(label,value)=>el(`#rs-filters [aria-label="${label}"]`).value=value;
        window.paperIds=()=>[...doc().querySelectorAll('#library-rows tr')].map(row=>Number(row.dataset.paper)).sort((a,b)=>a-b);
        navigate('/desktop');void 0""")
    wait("typeof doc().defaultView.refreshLibrary==='function'")
    js("doc().defaultView.refreshLibrary();void 0")
    wait("scope('验收父夹')!==undefined && topic('供应链管理')!==undefined")
    js("scope('验收父夹').click();void 0")
    wait("JSON.stringify(paperIds())==='[1,2,3,4]'")
    js("topic('供应链管理').click();void 0")
    wait("topic('供应链管理').getAttribute('aria-pressed')==='true' && JSON.stringify(paperIds())==='[1,2,3,4]'")
    js("""const view=doc().defaultView;
        topic('运营管理').dispatchEvent(new view.MouseEvent('click',{bubbles:true,ctrlKey:true}));void 0""")
    wait("topic('运营管理').getAttribute('aria-pressed')==='true' && JSON.stringify(paperIds())==='[1,2,3,4]'")
    js("""el('#rs-filters').parentElement.open=true;
        setField('研究方法','博弈论');setField('起始年份','2025');setField('结束年份','2025');
        el('#rs-filters input[type=checkbox]').checked=true;
        press('#rs-filters button','应用');void 0""")
    wait("JSON.stringify(paperIds())==='[1,2]'")
    for name in ("筛选甲","筛选乙"):
        js(f"el('#tag-options input[data-name=\"{name}\"]').click();void 0")
        wait("el('#tag-filter-summary')?.textContent.includes('标签 · '+"+str(1 if name=="筛选甲" else 2)+")")
    wait("JSON.stringify(paperIds())==='[1]'")
    js("""el('#translation-filter').value='available';
        el('#translation-filter').dispatchEvent(new Event('change'));void 0""")
    wait("JSON.stringify(paperIds())==='[1]' && topic('供应链管理').querySelector('small').textContent==='1'")
    assert js("el('tr[data-paper=\"1\"] .compact-topic').title.includes('供应链管理 › 供应链网络 › 网络稳定性')")
    shot("stage4-combined-library-filters")
    for pid in (1,2,3,4):
        assert library.list_papers(root,research_filter=db.dump({"ids":[pid]}))["total"]==1
    js("tap('#rs-open-candidates');void 0")
    wait("el('section[aria-label=\"候选主题\"]')?.hidden===false")
    wait("typeof el('#rs-insights')?.onclick==='function'")
    js("tap('#rs-insights');void 0")
    wait("el('#rs-overview details')!==null")
    js("""const cross=[...doc().querySelectorAll('#rs-overview details')].find(d=>d.firstChild.textContent.startsWith('交叉主题'));
        cross.open=true;
        [...cross.querySelectorAll('button')].find(b=>b.textContent.includes('网络稳定性')&&b.textContent.includes('供应链韧性')).click();void 0""")
    wait("JSON.stringify(paperIds())==='[1,2,3,4]'")
    shot("stage4-cross-topic-drilldown")
    assert not invocations and not searches
    print("F01 native combined collection, parent subjects, Ctrl, method, tags, year and saved translation; E03 cross-topic drilldown IDs 1–4. M0 S0",base,flush=True)
    with db.connect(root) as c:
        c.execute("UPDATE papers SET author_keywords_json='[]'")
        c.execute("UPDATE papers SET author_keywords_json='[\"合成共同词\"]' WHERE id BETWEEN 5 AND 9")
        research.assign(c,tree,1,5,{"rev":0,"links":[]})
        c.execute("INSERT INTO research_exclusions VALUES(6,?)",(primary,))
        assert research_insights.potential(c)==[dict(word="合成共同词",papers=[7,8,9],
            signature=research_insights.digest(["合成共同词",[7,8,9]]))]
    js("navigate('/desktop/research');void 0")
    wait("typeof el('#rs-insights')?.onclick==='function'")
    if not js("el('#rs-overview').hidden"):
        js("tap('#rs-insights');void 0")
    js("tap('#rs-insights');void 0")
    wait("el('#rs-overview')?.textContent.includes('共同关键词 · 1')")
    assert not js("el('#rs-outline').value.includes('合成共同词')")
    js("""window.words=()=>[...doc().querySelectorAll('#rs-overview details')].find(d=>d.firstChild.textContent.includes('共同关键词'));
        words().open=true;[...words().querySelectorAll('button')].find(b=>b.textContent==='合成共同词 · 3').click();void 0""")
    wait("JSON.stringify(paperIds())==='[7,8,9]'")
    js("navigate('/desktop/research');void 0")
    wait("words()?.querySelectorAll('button').length===3")
    js("""words().open=true;el('#rs-outline').value='保留另一个草稿';
        press('#rs-overview button','填入草稿');void 0""")
    wait("el('dialog[aria-label=\"共同关键词草稿\"]')?.open===true")
    assert js("[...el('dialog[aria-label=\"共同关键词草稿\"]').querySelectorAll('button')].find(b=>b.textContent==='预览所选草稿').disabled")
    js(f"""const dialog=el('dialog[aria-label="共同关键词草稿"]'), target=dialog.querySelector('select');
        target.value='{primary}';target.dispatchEvent(new Event('change'));void 0""")
    shot("stage4-common-word-parent")
    js("press('dialog[aria-label=\"共同关键词草稿\"] button','预览所选草稿');void 0")
    wait("el('#rs-rows')?.textContent.includes('网络稳定性　细分词 · 合成共同词')")
    assert js("el('#rs-outline').value==='保留另一个草稿'")
    shot("stage4-common-word-draft")
    js("press('#rs-overview button','忽略本组');void 0")
    wait("el('#rs-overview')?.textContent.includes('共同关键词 · 0')")
    with db.connect(root) as c:
        assert c.execute("SELECT max(id) FROM research_versions").fetchone()[0]==1
        assert not research_insights.potential(c)
        assert research.state(c,5)["mode"]=="cleared" and research.state(c,6)["excluded"]==[primary]
    assert not invocations and not searches
    print("E02 native common keywords scope IDs 7–9, protected IDs 5–6, explicit draft and persisted ignore. M0 S0",base,flush=True)


def verify_stage4_exports():
    import csv,io
    from zipfile import ZipFile
    from app import exports,organization,research

    with db.connect(root) as c:
        c.execute("UPDATE papers SET title='=1+1',year=2025 WHERE id=1")
        organization.replace_tags(c,1,["原有自由标签"],"user")
    wait("typeof doc().defaultView.refreshLibrary==='function'")
    js("doc().defaultView.refreshLibrary();void 0")
    wait("el('tr[data-paper=\"1\"] .paper-link')?.textContent==='=1+1'")
    js("""window.startExport=()=>{
        if(!el('tr[data-paper="1"] input').checked)tap('tr[data-paper="1"] input');
        tap('#open-exports');tap('#selection-form button.primary');
    };startExport();void 0""")
    wait("el('#notice').textContent.includes('已提交导出 #1')")

    def saved(export_id):
        end=time.monotonic()+12
        while time.monotonic()<end:
            result=exports.status(root,export_id)
            if result["status"]=="succeeded":
                with db.connect(root) as c:
                    snapshot=root/c.execute("SELECT snapshot_relpath FROM exports WHERE id=?",(export_id,)).fetchone()[0]
                return result, exports.download(root,export_id), exports.digest(snapshot)
            time.sleep(.15)
        raise AssertionError(f"导出 {export_id} 没有完成：{result['status']}")

    def contents(path):
        with ZipFile(path) as archive:
            assert archive.testzip() is None
            files=archive.namelist()
            assert files==["index.csv","notes/paper-000001.md"]
            header,row=list(csv.reader(io.StringIO(archive.read(files[0]).decode("utf-8-sig"))))
            assert header==["题名","作者","年份","分类","标签","笔记文件"] and row[0]=="'=1+1"
            note=archive.read(files[1]).decode("utf-8")
            assert "## AI 阅读笔记" in note and "原有自由标签" in note
            return row,note

    first,old_zip,snapshot_digest=saved(1)
    original=exports.digest(old_zip)
    old_row,old_note=contents(old_zip)
    assert "网络稳定性" in old_row[3] and "网络稳定性" in old_note
    js("""const view=doc().defaultView;
        const target=[...doc().querySelectorAll('#subjects button')].find(b=>b.title.endsWith(' › 供应链韧性'));
        target.dispatchEvent(new view.MouseEvent('contextmenu',{bubbles:true,cancelable:true}));
        [...el('dialog[aria-label="主题操作"]').querySelectorAll('button')].find(b=>b.textContent==='把所选论文设为核心').click();void 0""")
    wait("el('tr[data-paper=\"1\"] .compact-topic')?.textContent.includes('供应链韧性')")
    js("startExport();void 0")
    wait("el('#notice').textContent.includes('已提交导出 #2')")
    _,new_zip,_=saved(2)
    new_row,new_note=contents(new_zip)
    assert "供应链韧性" in new_row[3] and "供应链韧性" in new_note and exports.digest(old_zip)==original
    with db.connect(root) as c:
        tree=research.nodes(c)
        assert sum(link["role"]=="core" for link in research.state(c,1,tree)["links"])==1

    old_zip.write_bytes(b"synthetic damage to the generated archive only")
    js(f"""window.oldDownload=0;doc().defaultView.fetch('{first['download_url']}')
        .then(reply=>oldDownload=reply.status);void 0""")
    wait("oldDownload===409")
    js(f"""window.oldRetry=0;doc().defaultView.fetch('/api/v1/jobs/{first['job_id']}/retry',{{
        method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{mode:'failed'}})
    }}).then(reply=>oldRetry=reply.status);void 0""")
    wait("oldRetry===202")
    resumed,repaired,current_digest=saved(1)
    assert resumed["job_id"]!=first["job_id"] and snapshot_digest==current_digest
    assert exports.digest(repaired)==original and contents(repaired)==(old_row,old_note)
    js("navigate('/exports');void 0")
    wait("doc().querySelectorAll('a[href^=\"/exports/\"]').length===2")
    shot("stage4-export-snapshots")
    assert not invocations and not searches
    print("F03 native new and recovered old zip, 6 CSV fields, formula guard and note grouping; old zip SHA-256",original,
          "snapshot SHA-256",snapshot_digest,"M0 S0",base,flush=True)


def verify_stage4_workspace():
    from app import research

    with db.connect(root) as c:
        before=research.state(c,1)
    wait("el('tr[data-paper=\"1\"]')!==null")
    for title in ("迁移目标","验收收藏"):
        js("tap('#new-collection');void 0")
        wait("el('#collection-dialog')?.open===true")
        js(f"el('#collection-name').value='{title}';tap('#collection-submit');void 0")
        wait(f"el('#list-scope').textContent==='{title}' && !el('#collection-dialog').open")
    js("tap('#current-tab');void 0")
    wait("el('tr[data-paper=\"1\"]')!==null && el('[data-collection=\"2\"]')!==null")
    js("tap('tr[data-paper=\"1\"] input');tap('#add-memberships');void 0")
    wait("el('#collection-dialog')?.open===true")
    js("el('#collection-target').value='2';tap('#collection-submit');void 0")
    wait("el('#notice')?.textContent.includes('已归入 1 篇')")
    js("""if(el('tr[data-paper="1"] input').checked)tap('tr[data-paper="1"] input');
        tap('[data-collection="2"]');void 0""")
    wait("el('#list-scope').textContent==='验收收藏' && doc().querySelectorAll('#library-rows tr').length===1")
    js("tap('#move-collection');el('#collection-target').value='1';tap('#collection-submit');void 0")
    wait("el('#list-scope').textContent==='迁移目标 / 验收收藏'")
    js("tap('tr[data-paper=\"1\"]');void 0")
    wait("el('#edit-tags')?.getAttribute('href')?.includes('/papers/1?')")
    js("""window.tagDoc=()=>document.querySelector('body>dialog iframe:not([hidden])')?.contentDocument;
        tap('#edit-tags');void 0""")
    wait("tagDoc()?.querySelector('#new-tag')!==null && tagDoc()?.querySelector('#new-tag')!==undefined")
    assert js("tagDoc().querySelector('#organization-category').disabled")
    js("""const tags=tagDoc();tags.querySelector('#new-tag').value='独立自由标签';
        tags.querySelector('#add-tag').click();tags.querySelector('#save-organization').click();void 0""")
    wait("tagDoc()?.querySelector('#organization-message')?.textContent.includes('已保存')")
    js("document.querySelector('body>dialog>button').click();void 0")
    wait("el('tr[data-paper=\"1\"]')?.textContent.includes('独立自由标签')")
    js("tap('tr[data-paper=\"1\"] td:last-child button');void 0")
    wait("el('tr[data-paper=\"1\"]')===null")
    js("tap('#archived-tab');void 0")
    wait("el('tr[data-paper=\"1\"] td:last-child button')?.textContent==='恢复'")
    js("tap('tr[data-paper=\"1\"] td:last-child button');void 0")
    wait("el('tr[data-paper=\"1\"]')===null")
    js("tap('[data-collection=\"2\"]');void 0")
    wait("el('tr[data-paper=\"1\"]')?.textContent.includes('独立自由标签')")
    js("""window.legacyWrite=0;doc().defaultView.fetch('/api/v1/papers/1/organization',{
        method:'PATCH',headers:{'Content-Type':'application/json'},body:JSON.stringify({category_id:null,expected_version:1})
    }).then(reply=>legacyWrite=reply.status);void 0""")
    wait("legacyWrite===409")
    with db.connect(root) as c:
        assert research.state(c,1)["links"]==before["links"]
        assert c.execute("SELECT parent_id FROM collections WHERE id=2").fetchone()[0]==1
        assert c.execute("SELECT 1 FROM collection_papers WHERE collection_id=2 AND paper_id=1").fetchone()
        assert c.execute("SELECT archived_at FROM papers WHERE id=1").fetchone()[0] is None
    shot("stage4-legacy-workspace-restored")
    assert not invocations and not searches
    print("F02 native collect, move collection, edit classic free tags, archive and restore; old classification write 409, formal scope preserved. M0 S0",base,flush=True)


def execute():
    try:

        wait("typeof navigate==='function'")
        js("""window.doc=()=>document.querySelector('main iframe:not([hidden])').contentDocument;
            window.el=s=>doc().querySelector(s);
            window.tap=s=>el(s).click();void 0""")
        if os.getenv("QA_PHASE1_FOLLOWUP")=="1":
            verify_phase1()
            return
        if phase2:
            verify_phase2()
            return
        if stage2_gate:
            verify_stage2_restart() if restart else verify_stage2_gate()
            return
        if stage2_filter:
            verify_stage2_filter()
            return
        if stage2_import:
            verify_stage2_import_restart() if restart else verify_stage2_import()
            return
        if stage2_runs:
            try:
                verify_stage2_runs()
            finally:
                release_reply.set()
            return
        if stage2_wire:
            try:
                verify_stage2_wire()
            finally:
                release_reply.set()
            return
        if stage2_doi:
            try:
                verify_stage2_doi()
            finally:
                release_reply.set()
            return
        if stage2_guard:
            verify_stage2_guard()
            return
        if stage2_restore:
            verify_stage2_restore()
            return
        if stage2_manual:
            try:
                verify_stage2_manual()
            finally:
                release_reply.set()
            return
        if stage3_reference:
            verify_stage3_reference()
            return
        if stage4_personal:
            verify_stage4_personal()
            return
        if stage4_history:
            verify_stage4_history()
            return
        if stage4_mixed:
            verify_stage4_mixed()
            return
        if stage4_legacy:
            verify_stage4_legacy()
            return
        if stage4_terms:
            verify_stage4_terms()
            return
        if stage4_filters:
            verify_stage4_filters()
            return
        if stage4_exports:
            verify_stage4_exports()
            return
        if stage4_workspace:
            verify_stage4_workspace()
            return
        if restart:
            wait("document.querySelectorAll('header nav div').length===10")
            wait("el('#pdf-panes')?.dataset.view==='compare' && el('#zh-pdf-image').naturalWidth>0")
            wait("el('#pdf-zoom').textContent==='125%'")
            if stage4_positions:
                assert js("el('#pdf-page').value==='2' && el('#zh-pdf-page').value==='3' && el('#zh-pdf-zoom').textContent==='150%'")
            shot("restart")
            js("navigate('/desktop')")
        wait("el('#primary-model')?.options.length===3")
        wait("el('#library-rows tr')!==null")
        js("tap('tr[data-paper=\"1\"]')")
        if restart:
            wait("el('#rs-links .rs-chip')!==null && el('#rs-links').querySelectorAll('.rs-chip').length===2")
            with db.connect(root) as con:
                pref=json.loads(con.execute("SELECT data FROM research_layout").fetchone()[0])
                assert pref["width"]==354 and pref["part3"] and pref["part4"]
            assert not invocations
            previous=js("el('#primary-model').value")
            select_library(base/"second","create")
            wait("el('#subjects').textContent.includes('建立领域')")
            assert js("document.querySelectorAll('header nav div').length===0 && !el('#rs-links').textContent.includes('供应链')")
            assert js("el('#primary-model').value")==previous
            shot("second-library")
            select_library(root,"open")
            wait("document.querySelectorAll('header nav div').length===10 && el('#subjects').textContent.includes('供应链管理')")
            assert not invocations
            print("RESTART PASS",base)
            assert not searches
            print("physical requests M=0 S=0")
            return
        import ctypes
        from Microsoft.Web.WebView2.Core import CoreWebView2Environment
        print("WebView2",CoreWebView2Environment.GetAvailableBrowserVersionString(),
              "system DPI",ctypes.windll.user32.GetDpiForSystem(),"forced scale",scale,
              "devicePixelRatio",js("devicePixelRatio"),
              "CSS screen",js("[screen.width,screen.height]"))
        if not js("el('#workspace-detail').hidden"):
            js("el('#rs-resize').dispatchEvent(new KeyboardEvent('keydown',{key:'ArrowLeft'}));void 0")
            wait("el('#workspace-detail').offsetWidth===354")
            time.sleep(.35)
        js("""const frame=doc().defaultView,original=frame.fetch.bind(frame);
            window.order=[];
            frame.fetch=async(...args)=>{
                const response=await original(...args);
                if(String(args[0]).endsWith('/workspace-detail')){
                    const id=String(args[0]).split('/').at(-2);
                    if(id==='2')await new Promise(done=>setTimeout(done,1800));
                    order.push(id);
                }
                return response;
            };void 0""")
        js("""for(let i=0;i<20;i++){tap('tr[data-paper="2"]');tap('tr[data-paper="1"]')}void 0""")
        wait("el('#rs-links button')!==null")
        wait("order.filter(id=>id==='2').length===20")
        assert js("order.indexOf('1')<order.lastIndexOf('2') && el('#rs-links').querySelectorAll('.rs-chip').length===3 && el('#detail-reader').href.includes('/1?')")
        js("el('#rs-search').value='供应链';el('#rs-search').dispatchEvent(new Event('input'));void 0")
        assert js("!el('#subjects').textContent.includes('冲击传播') && !el('#rs-links select:last-child')?.textContent.includes('冲击传播')")
        js("el('#rs-search').value='';el('#rs-search').dispatchEvent(new Event('input'));void 0")
        for w,h in [(1440,950),(1280,800),(960,650)]:
            window.resize(w,h)
            time.sleep(.8)
            if js("el('#workspace-detail').hidden"):js("tap('#toggle-detail')")
            wait("el('#rs-links .rs-chip')!==null")
            assert js("!el('#subjects').textContent.includes('冲击传播')")
            assert js("el('#rs-links').querySelectorAll('.rs-chip').length===3")
            assert js("doc().documentElement.clientWidth===doc().documentElement.scrollWidth")
            print(w,js("[doc().documentElement.clientWidth,doc().documentElement.scrollWidth,el('#workspace-detail').hidden]"))
            shot("library-"+str(w))
        assert js("doc().defaultView.innerWidth>740||el('#collection-pane').hidden")
        window.resize(1440,950)
        wait("doc().defaultView.innerWidth>=980")
        js("doc().defaultView.focus();el('#subjects > details > summary button').focus();void 0")
        key("ArrowLeft",37)
        assert js("!el('#subjects > details').open")
        key("ArrowRight",39)
        assert js("el('#subjects > details').open")
        key("ArrowRight",39)
        assert js("doc().activeElement===el('#subjects > details > details > summary button')")
        key("End",35)
        assert js("doc().activeElement===[...doc().querySelectorAll('#subjects button')].at(-1)")
        for i in range(1,9):
            js(f"doc().defaultView.focus();el('#rs-rail button:nth-child({i})').focus();void 0")
            key("Enter",13)
            wait(f"doc().querySelectorAll('.rs-part')[{i-1}].open && doc().activeElement===doc().querySelectorAll('.rs-part')[{i-1}].firstChild",2)
            key("Escape",27)
            assert js(f"doc().activeElement===el('#rs-rail button:nth-child({i})')")
            if i < 8:
                key("Tab",9)
                assert js(f"doc().activeElement===el('#rs-rail button:nth-child({i+1})')")
                key("Tab",9,8)
                assert js(f"doc().activeElement===el('#rs-rail button:nth-child({i})')")
        if js("el('#workspace-detail').hidden"):js("tap('#toggle-detail')")
        js("tap('#rs-rail button:nth-child(4)')")
        wait("doc().querySelectorAll('.rs-part')[3].open")
        js("tap('#rs-links .rs-chip')")
        wait("el('#rs-links').querySelectorAll('.rs-chip').length===2")
        js("tap('#toggle-detail');tap('tr[data-paper=\"2\"]')")
        assert js("el('#workspace-detail').hidden")
        shot("collapsed")
        js("""const frame=doc().defaultView,original=frame.fetch.bind(frame);
            window.libraryPolls=0;frame.fetch=(...args)=>{
                if(String(args[0]).endsWith('/desktop/api/status'))libraryPolls++;
                return original(...args)
            };void 0""")
        wait("libraryPolls>=1")
        js("navigate('/desktop/research')")
        wait("el('#rs-tree button')!==null")
        inactive=js("libraryPolls")
        time.sleep(4.7)
        assert js("libraryPolls")==inactive
        js("doc().defaultView.focus();el('#rs-tree button').focus();void 0")
        key("End",35)
        assert js("doc().activeElement===[...doc().querySelectorAll('#rs-tree button')].filter(b=>b.getClientRects().length).at(-1)")
        key("Home",36)
        assert js("doc().activeElement===el('#rs-tree button')")
        js("""const input=el('#rs-manager-search');input.value='管理研究';input.dispatchEvent(new Event('input'));void 0""")
        assert js("el('#rs-tree').textContent.includes('供应链韧性') && !el('#rs-tree').textContent.includes('网络稳定性') && !el('#rs-tree').textContent.includes('恢复')")
        js("""const input=el('#rs-manager-search');input.value='';input.dispatchEvent(new Event('input'));void 0""")
        print("Keyboard native tree traversal and 4.7 s hidden library silence",flush=True)
        assert js("!el('#rs-preview').disabled")
        js("""const body=el('#rs-outline'), frame=doc().defaultView, earlier=frame.fetch.bind(frame);
            window.latePreview=false;
            frame.fetch=async(...args)=>{
                const result=await earlier(...args);
                if(String(args[0]).includes('research/preview')){
                    await new Promise(done=>setTimeout(done,450));latePreview=true;
                }
                return result;
            };
            body.value='不应显示的旧版本';tap('#rs-preview');body.value='新版本';body.dispatchEvent(new Event('input'));void 0""")
        wait("latePreview")
        time.sleep(.25)
        assert js("el('#rs-publish').hidden && !el('#rs-rows').children.length")
        js("el('#rs-outline').value='测试领域\\n  主题甲\\n    子主题\\n      细分\\n        超深';tap('#rs-preview')")
        wait("el('#rs-rows').textContent.includes('超过三级')")
        assert js("""!!el('a[href$="fmt=blank"]') && !!el('a[href$="fmt=example"]') && !!el('#rs-md') && !!el('#rs-txt')""")
        window.resize(1440,950)
        time.sleep(.7)
        shot("manager")
        assert js("!el('#rs-tree').textContent.includes('冲击传播')")
        js("el('#rs-preview').focus();void 0")
        js("tap('#rs-insights')")
        wait("el('#rs-overview details')!==null")
        shot("overview")
        js("tap('#rs-overview details button')")
        wait("el('#library-rows')!==null && doc().querySelectorAll('#library-rows tr').length===1")
        js("navigate('/desktop/research')")
        open_reference_panel()
        authorize_reference_search()
        shot("discovery")
        js("tap('#rs-discover');tap('#rs-audit')")
        wait("el('#rs-review .review-row')!==null")
        shot("review")
        js("navigate('/desktop/tasks')")
        wait("el('#task-groups')!==null")
        time.sleep(.6)
        shot("tasks")
        for i in range(10,0,-1):
            js("navigate('/desktop/papers/"+str(i)+"')")
            wait("el('#pdf-image')?.naturalWidth>0")
        js("tap('#read-compare')")
        wait("el('#pdf-panes').dataset.view==='compare'&&el('#zh-pdf-image').naturalWidth>0")
        js("tap('#pdf-zoom-in')")
        wait("el('#pdf-zoom').textContent==='125%'")
        if stage4_positions:
            js("""for(const [id,value] of [['#pdf-page','2'],['#zh-pdf-page','3']]){
                const input=el(id); input.value=value; input.dispatchEvent(new Event('change'));
            }tap('#zh-pdf-zoom-in');tap('#zh-pdf-zoom-in');void 0""")
            wait("el('#pdf-page').value==='2' && el('#zh-pdf-page').value==='3' && el('#zh-pdf-zoom').textContent==='150%'")
        time.sleep(1)
        shot("reader")
        with db.connect(root) as con:
            assert con.execute("SELECT count(*) FROM tex_tasks").fetchone()[0]==1
            assert con.execute("SELECT published_version FROM tex_tasks").fetchone()[0]=="a"*32
        assert not invocations
        assert len(searches)==1
        print("physical requests M=0 S=1 (legacy search regression)")
        print("PASS",base,flush=True)
    except Exception:
        errors.append(True)
        traceback.print_exc()
        print("GUI verification failed",base,flush=True)
        if window.events.loaded.is_set():
            try:
                print(js("typeof doc==='function' && doc()?.body?.innerText.slice(0,450)"))
                shot('error')
            except Exception:
                traceback.print_exc()
    finally:
        if window.events.shown.is_set():
            try:
                window.destroy()
            except webview.errors.WebViewException:
                errors.append(True)
errors=[]
try:
    webview.start(execute,gui="edgechromium",private_mode=False,storage_path=str(path/"webview"))
finally:
    server.should_exit=True
    thread.join(10)
if not restart and not errors and (stage2_gate or stage2_import or stage2_guard or stage2_restore or stage3_reference=="valid" or not metered) and not (stage4_history or stage4_terms or stage4_filters or stage4_exports or stage4_workspace or historical_fixture) and os.getenv("QA_PHASE1_FOLLOWUP")!="1":
    import subprocess
    subprocess.run([sys.executable,"-X","utf8",__file__,tag],check=True)
sys.exit(bool(errors))
