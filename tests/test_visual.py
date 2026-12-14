"""Offline RC11 acceptance. No real endpoint, credential or external fixture."""
import asyncio,base64,json,os,shutil
from pathlib import Path
import httpx,pytest
from app import db,visual as v,desktop_backup
from app.model_connections import ModelConnections
from app.config import Settings
from app.pdf.document import parse
from app.imports import persist
from app.visual_input import fitz,digest,decide,Caps,material
from app.pdf.visual_tex import artifact,safe,combine

def fixture(root,total=17):
    db.initialize(root)
    file=root/"pdfs/1.pdf"
    with fitz.open() as doc:
        for i in range(1,total+1):
            page=doc.new_page(width=510,height=730)
            page.insert_text((15,48),"Received November 17\nJohn Smith\nDOI 10.1234/a",fontsize=8)
            page.insert_text((145,48),f"Abstract. Study of networks. Physical page {i}.\nThe hypothesis depends on the convexity of costs.")
            page.add_text_annot((40,100),"PRIVATE_NOTE")
        doc.embfile_add("PRIVATE_FILE",b"secret")
        doc.save(file)
    data=file.read_bytes()
    with db.connect(root) as con:
        pid=persist(con,dict(original_name="synthetic.pdf",sha256=digest(data),byte_size=len(data),id=-1),parse(file))
        con.execute("update papers set storage_state='ready' where id=?",(pid,))
        con.execute("INSERT INTO visual_caps VALUES(?,?)",(digest([ModelConnections(settings=config(root)).role_choices()["translation"].identity(),"https://mock.example","chat/completions"]),Caps(pdf=2,image=100,context=1000000,output=16384,source="mock").model_dump_json()))
    return data

def config(root): return Settings(root,doi_enabled=False,model_base_url="https://mock.example",model_name="test",model_api_key="fake")

def sample(n,long=False):
    def block(i,role,source,tex,**extra):
        return dict(id=f"P{n:03d}-B{i:02d}",role=role,source=source,tex=tex,join="new_paragraph")|extra
    blocks=[]
    if n==1:
        blocks=[block(1,"title","Networks","网络形成与成本约束"),block(2,"publication","Received November 17","John Smith · 11 月 17 日 · DOI 10.1234/a"),block(3,"abstract","Abstract","摘要　本文讨论网络形成的成本条件。"),block(4,"body","depends on","稳定网络的存在取决于")]
    elif n==2:
        blocks=[block(1,"body","convexity","成本函数的凸性。",join="continue",prev="P001-B04",rev=1)]
    else:
        blocks=[block(1,"section","Study",f"{n-2}　网络结构与假设检验"),block(2,"body","Study",r"考察节点 $x_i^2$ 的边际成本。观察到的相关性不足以说明因果关系。\footnote{模型样例，仅作排版验证。}")]
    if long: blocks.append(block(9,"body","long","网络中各节点的成本与相邻节点的选择有关。"*240))
    return dict(page=n,blocks=blocks,terms=["network=网络"],uncertain=["核对"],carry={"source_tail":"depends on"})

def reply(obj):
    return httpx.Response(200,json=dict(choices=[dict(finish_reason="stop",message=dict(content=json.dumps(obj)))],
             usage=dict(prompt_tokens=1234,completion_tokens=200,total_tokens=1434)))

def mock(calls,fail=None,long=False):
    async def respond(req):
        items=json.loads(req.content)["messages"][1]["content"]
        ctx=json.loads(items[0]["text"])
        n=ctx.get("page",0)
        files=[base64.b64decode(i["file"]["file_data"].split(",")[1]) for i in items if i["type"]=="file"]
        images=[i for i in items if i["type"]=="image_url"]
        counts=[]
        for data in files:
            assert b"PRIVATE" not in data
            with fitz.open(stream=data,filetype="pdf") as d:
                assert not d.embfile_count() and not any(p.first_annot for p in d)
                counts.append(len(d))
        calls.append((n,counts,len(images),ctx.get("previous")))
        if fail and n in fail: return await fail[n]()
        if n: return reply(sample(n,long))
        return reply(dict(snapshot=ctx["snapshot"],original=ctx["original"],checked=[b["id"] for b in ctx["index"]],uncertain=[],
             changes=[dict(id=ctx["index"][0]["id"],rev=ctx["index"][0]["rev"],op="replace",reason="术语统一",tex="网络形成的成本约束")]))
    return httpx.MockTransport(respond)

def engine(root,calls,fail=None):
    cfg=config(root)
    return v.Visual(root,ModelConnections(settings=cfg),lambda:cfg,mock(calls,fail))

async def go(e,action,**kw):
    plan=e.quote(1,v.Options(action=action,**kw))
    token=os.urandom(16).hex()
    e.quotes[token]=(1,float("inf"),plan)
    e.submit(1,token)
    e.submit(1,token)
    await e.tasks[1]
    e.submit(1,token)
    return v.load(e.root,1)

def test_a1_a2(tmp_path):
    data=fixture(tmp_path,2)
    def check(mode="auto",**kw):
        cap=Caps(context=64000,output=4000,**kw)
        return decide(dict(model="m",base="test",spec=cap.model_dump()),mode,[("original",[2],data)],180,dict(page=2))[1]["mode"]
    for p,i,kind in [(1,1,"pdf"),(0,1,"image"),(1,0,"pdf")]: assert check(pdf=p,image=i)==kind
    assert check(pdf=1,image=1,prefer_image=True,pixels=10)=="pdf"
    for kw in ({},{"image":0},{"pdf":1,"file_mb":.001},{"image":1,"pixels":5},{"mode":"pdf","image":1}):
        with pytest.raises(ValueError): check(**kw)
    for dpi in (180,240):
        print("DPI",dpi,len(material(data,[1],"image",dpi,Caps())[0]))
    for bad in [r"\input{foo}",r"\write18{calc}",r"\csname",r"\begin{filecontents}",r"\newpage",r"^^5cinput",r"\special{a}"]:
        with pytest.raises(ValueError): safe(bad)

@pytest.mark.parametrize("mode",["pdf","image"])
def test_e1_c2(tmp_path,mode):
    fixture(tmp_path)
    calls=[]
    e=engine(tmp_path,calls)
    async def run():
        s=await go(e,"both",mode=mode,review_mode=mode)
        assert s["review"],(s["status"],calls)
        d=s["draft"]
        print("E1",mode,d["pages"],[c[:3] for c in calls])
        assert d["pages"]<17 and [c[0] for c in calls]==list(range(1,18))+[0]
        assert all(c[1:3]==(([1],0) if mode=="pdf" else ([],1)) for c in calls[:-1])
        assert calls[-1][1:3]==(([17],0) if mode=="pdf" else ([],17))
        file=artifact(tmp_path,1,d["version"])/"translation.pdf"
        shutil.copy(file,Path(os.environ.get("RC9_RUN", tmp_path))/(mode+".pdf"))
        await e.local(1,dict(action="apply",version=d["version"],generation=s["generation"],accept=["P001-B01"]))
        await e.tasks[1]
        s=v.load(tmp_path,1)
        assert s.get("final") and file.is_file() and len(calls)==18
        await e.local(1,dict(action="edit",page=1,data=sample(1),generation=s["generation"]))
        with pytest.raises(v.RequestError): e.quote(1,v.Options(action="redo",pages=[1]))
        with pytest.raises(v.RequestError): await e.local(1,dict(action="apply",generation=s["generation"],version=d["version"]))
        with db.connect(tmp_path) as con:
            logs=[dict(r) for r in con.execute("SELECT * FROM visual_events")]
        assert all(t not in json.dumps(logs,ensure_ascii=False) for t in ("fake","网络形成","PRIVATE","John Smith","base64"))
        (Path(os.environ.get("RC9_RUN", tmp_path))/(mode+".jsonl")).write_text("\n".join(map(db.dump,logs)),encoding="utf8")
    asyncio.run(run())

def test_a3_b3(tmp_path):
    fixture(tmp_path,5)
    calls=[]
    async def timeout(): raise httpx.ReadTimeout("test")
    async def broken(): return reply({})
    e=engine(tmp_path,calls,{2:broken,4:timeout})
    async def run():
        s=await go(e,"both",review_mode="auto")
        assert [r["state"] for r in s["rows"]]==["已完成","需要处理","已完成","结果未知","未发送"],s
        assert calls[2][-1] is None
        e.recover()
        s=await go(e,"draft")
        assert [c[0] for c in calls]==[1,2,3,4,5]
        assert not s["draft"]["complete"]
        with pytest.raises(v.RequestError): e.quote(1,v.Options(action="review",review_mode="auto"))
        e.quotes["expired"]=(1,0,{})
        with pytest.raises(v.RequestError): e.submit(1,"expired")
    asyncio.run(run())

def test_b2_e2(tmp_path):
    fixture(tmp_path,4)
    calls=[]
    e=engine(tmp_path,calls)
    async def run():
        s=await go(e,"trial",pages=[2])
        assert s["rows"][1]["warning"]
        s=await go(e,"draft",pages=[1,3,4])
        assert calls[2][-1] is None and calls[3][-1]
        assert [c[0] for c in calls]==[2,1,3,4]
        with db.connect(tmp_path) as con: con.execute("UPDATE visual_caps SET spec=?",(Caps(image=2,context=100000,output=10000).model_dump_json(),))
        with pytest.raises(ValueError): e.quote(1,v.Options(action="review",review_mode="auto"))
    asyncio.run(run())

def test_c1(tmp_path):
    data=fixture(tmp_path,1)
    obj=sample(1,True)
    obj["blocks"].append(dict(id="P001-B10",source="figure",role="figure",crop=[0,0,1,.15],tex="图 1　样页",join="standalone"))
    d=v.compile_pdf(tmp_path,1,data,[dict(page=1,rev=1,data=obj,state="已完成")])
    assert d["pages"]>1
    print("C1",d)


def test_f1(tmp_path,monkeypatch):
    from test_research_core import old,insert_papers,seed_translation
    root,_=old(tmp_path,monkeypatch,29)
    insert_papers(root,1)
    seed_translation(root)
    version="d"*32
    folder=artifact(root,1,version)
    folder.mkdir(parents=True)
    with fitz.open() as doc:
        doc.new_page().insert_text((60,60),"historical PDF")
        doc.save(folder/"translation.pdf")
    with db.connect(root) as c:
        c.execute("INSERT INTO tex_tasks(paper_id,source_sha256,plan_json,state) SELECT 1,sha256,'{}','paused' FROM papers")
        c.execute("INSERT INTO tex_items VALUES(1,'a',1,1,'saved')")
        c.execute("INSERT INTO tex_revisions(task_id,item_id,revision,tex,origin) VALUES(1,'a',1,'人工校订','manual')")
        c.execute("INSERT INTO tex_operations(task_id,kind,remaining_json,state) VALUES(1,'translation','[]','queued')")
        c.execute("INSERT INTO retranslation_items VALUES(1,'a',1,1,1,'暂存版本',1)")
        c.execute("INSERT INTO translated_pdfs VALUES(1,?,CURRENT_TIMESTAMP)",(version,))
        c.execute("INSERT INTO pdf_positions VALUES(1,'draft',?,1,1.25,33,9)",(version,))
    desktop_backup.create(root,tmp_path/"before.zip")
    db.initialize(root)
    db.initialize(root)
    desktop_backup.restore(tmp_path/"before.zip",tmp_path,"rollback")
    for path,no in [(root,31),(tmp_path/"rollback",29)]:
        with db.connect(path) as c:
            assert c.execute("pragma user_version").fetchone()[0]==no
            if no==31: assert not c.execute("SELECT * FROM visual_jobs").fetchall()
            assert c.execute("select tex from retranslation_items").fetchone()[0]=="暂存版本"
            assert c.execute("select tex from tex_revisions").fetchone()[0]=="人工校订"
            assert c.execute("select state from tex_tasks").fetchone()[0]=="paused"
            assert c.execute("select zoom from pdf_positions").fetchone()[0]==1.25
            with fitz.open(artifact(path,1,version)/"translation.pdf") as pdf: assert len(pdf)==1

@pytest.mark.parametrize("status",[401,402,429,503])
def test_global(tmp_path,status):
    fixture(tmp_path,2)
    calls=[]
    async def failed(): return httpx.Response(status)
    e=engine(tmp_path,calls,{1:failed})
    s=asyncio.run(go(e,"draft"))
    assert len(calls)==1 and s["rows"][1]["state"]=="未发送"
    assert s["rows"][0]["state"]==("结果未知" if status==503 else "需要处理")

def test_stop_restart_switch(tmp_path):
    fixture(tmp_path,2)
    calls=[]
    async def slow(): await asyncio.sleep(30)
    e=engine(tmp_path,calls,{1:slow})
    async def run():
        task=asyncio.create_task(go(e,"draft"))
        while not calls: await asyncio.sleep(.02)
        await e.close()
        s=await task
        assert s["rows"][0]["state"]=="结果未知"
        other=engine(tmp_path,calls)
        with pytest.raises(v.RequestError): other.submit(1,"missing")
        with db.connect(tmp_path) as con:
            s["running"]=True
            s["rows"][0]["state"]="等待响应"
            s["rows"][1].update(state="等待发送",before="未发送")
            v.save(con,s)
        other.recover()
        after=v.load(tmp_path,1)
        assert [r["state"] for r in after["rows"]]==["结果未知","未发送"] and len(calls)==1
    asyncio.run(run())

def test_compile_failure_repair(tmp_path):
    fixture(tmp_path,3)
    calls=[]
    async def bad():
        obj=sample(3)
        obj["blocks"][0]["tex"]="$"
        return reply(obj)
    e=engine(tmp_path,calls,{3:bad})
    async def run():
        s=await go(e,"both",review_mode="auto")
        assert s["rows"][2]["state"]=="需要处理" and not s["draft"]["complete"] and not s["review"]
        await e.local(1,dict(action="edit",page=3,data=sample(3),generation=s["generation"]))
        await e.local(1,dict(action="compile",generation=v.load(tmp_path,1)["generation"]))
        await e.tasks[1]
        assert v.load(tmp_path,1)["draft"]["complete"] and len(calls)==3
    asyncio.run(run())

def test_table_proof_formula(tmp_path):
    data=fixture(tmp_path,4)
    rows=[]
    for n,text in enumerate([r"\begin{longtable}{ll}名称 & 数值\\ \endhead 成本 & $x_i^2$\\",
                             r"收益 & $y_j$\\ \end{longtable} 证明：由",
                             r"\begin{align}x_i &= a_i+b_i\\",
                             r"y_j &= c_j\end{align} 可知命题成立。"],1):
        b=dict(id=f"P{n:03d}-B01",role="body",source="proof",tex=text,join="new_paragraph")
        if n>1: b.update(prev=f"P{n-1:03d}-B01",rev=1,join="continue")
        rows.append(dict(page=n,rev=1,state="已完成",data=v.validate(dict(page=n,blocks=[b]),n)))
    d=v.compile_pdf(tmp_path,1,data,rows)
    assert not d["warnings"] and all(all(x["range"]) for x in d["index"])
    rows[0]["locked"]=True
    rows[1]["data"]["blocks"][0]["join"]="replace"
    assert combine(rows)[1]


def test_resume_ten_then_seven(tmp_path):
    fixture(tmp_path,17)
    calls=[]
    e=engine(tmp_path,calls)
    async def run():
        await go(e,"draft",pages=list(range(1,11)))
        assert len(calls)==10
        await e.close()
        restarted=engine(tmp_path,calls)
        restarted.recover()
        s=await go(restarted,"draft")
        assert [x[0] for x in calls[10:]]==list(range(11,18))
        assert s["draft"]["complete"]
        print("resume", [x[0] for x in calls[:10]], [x[0] for x in calls[10:]])
        s=await go(restarted,"review",review_mode="auto")
        assert s["review"] and len(calls)==18 and calls[-1][0]==0
    asyncio.run(run())

def test_e2_after_compile(tmp_path):
    fixture(tmp_path,1)
    calls=[]
    with db.connect(tmp_path) as con:
        con.execute("UPDATE visual_caps SET spec=?",(Caps(image=2,context=100000,output=10000).model_dump_json(),))
    e=engine(tmp_path,calls)
    e.transport=mock(calls,long=True)
    s=asyncio.run(go(e,"both",review_mode="auto"))
    assert len(calls)==2 and s["draft"]["pages"]>1 and s["review"] and calls[-1][2]==1,s["status"]
    print("E2",s["status"])

def test_concurrent_quotes_and_cost(tmp_path):
    fixture(tmp_path,1)
    calls=[]
    e=engine(tmp_path,calls)
    with db.connect(tmp_path) as con:
        con.execute("UPDATE visual_caps SET spec=?",(Caps(image=2,context=100000,output=10000,input_price=10,output_price=20).model_dump_json(),))
    with pytest.raises(v.RequestError): e.quote(1,v.Options(action="draft",limit=.001))
    async def run():
        for k in ("first","second"):
            e.quotes[k]=(1,float('inf'),e.quote(1,v.Options(action="draft",limit=1)))
        e.submit(1,"first")
        with pytest.raises(v.RequestError): e.submit(1,"second")
        await e.tasks[1]
        with pytest.raises(v.RequestError): e.submit(1,"second")
        assert len(calls)==1
    asyncio.run(run())

def test_skip_and_retry(tmp_path):
    fixture(tmp_path,3)
    calls=[]
    async def broken(): return reply({})
    e=engine(tmp_path,calls,{1:broken})
    async def run():
        await e.local(1,dict(action="skip",page=2,generation=0))
        s=await go(e,"draft")
        assert not s["draft"]["complete"] and [x[0] for x in calls]==[1,3]
        e.transport=mock(calls)
        await go(e,"retry")
        assert [x[0] for x in calls]==[1,3,1]
        s=await go(e,"redo",pages=[2])
        assert s["draft"]["complete"] and len(calls)==4
    asyncio.run(run())


def test_verified_endpoints():
    from app.visual_input import defaults,cost,payload
    address="https://api.openai.com/v1"
    assert defaults("https://not-openai.example/v1","gpt-5.4").pdf==0
    assert defaults("https://api.deepseek.com","deepseek-v4-pro").image==0
    spec=defaults(address,"gpt-5.4")
    p=dict(base=address,model="gpt-5.4",spec=spec.model_dump())
    assert cost(p,300000,10000)==1.725
    p=dict(base="https://api.deepseek.com",model="deepseek-flash",spec=defaults("https://api.deepseek.com","deepseek-flash").model_dump())
    png=b"\0"*16+(4200).to_bytes(4,"big")+(100).to_bytes(4,"big")
    with pytest.raises(ValueError,match="4096"):
        payload(p,"image",[("original",list(range(15)),[png]*15)],{},True)
    with pytest.raises(ValueError,match="解析"):
        payload(p,"pdf",[("original",[1],[b""])],{},False)
    with pytest.raises(ValueError): safe(r"\label{a12}")

def test_binding_invalidates_quote(tmp_path):
    fixture(tmp_path,1)
    e=engine(tmp_path,[])
    plan=e.quote(1,v.Options(action="draft"))
    e.quotes["old"]=(1,float("inf"),plan)
    with db.connect(tmp_path) as con: con.execute("DELETE FROM visual_caps")
    with pytest.raises(v.RequestError): e.submit(1,"old")
    with db.connect(tmp_path) as con: assert not con.execute("SELECT * FROM visual_calls").fetchall()

def test_technical_only():
    obj=sample(1)
    obj["blocks"][1].update(tex="John Smith · DOI 10.1234/a")
    assert v.validate(obj,1) is obj
    with pytest.raises(ValueError): v.validate(obj,2)
    with pytest.raises(ValueError): v.validate({"page":3,"blocks":[]},3)
    assert v.validate({"page":3,"blocks":[],"blank":True},3)["blank"]
    obj["blocks"][0]["tex"]=r"\input{evil}"
    with pytest.raises(ValueError): v.validate(obj,1)

from app.prose import prose, restore

SENTENCE = "The results for 25 regions do not establish a causal relationship between costs and network stability. "
def article(page):
    for x in (320, 40):
        for y in (110,350):
            assert page.insert_textbox((x,y,x+230,y+220), SENTENCE*4, fontsize=10)>0

def test_local_routing():
    with fitz.open() as doc:
        page=doc.new_page(width=600,height=800)
        article(page)
        assert len(prose(page))==4
        data=doc.tobytes()
        page.insert_text((50,680),"SECRET",render_mode=3)
        assert prose(page) is None
        other=doc.new_page()
        article(other)
        other.draw_rect((20,10,70,25))
        assert prose(other) is None
    profile=dict(model="m",base="test",spec=Caps(pdf=2,context=64000,output=4000).model_dump())
    args=([("original",[1],data)],180,dict(page=1))
    body,meta=decide(profile,"auto",*args)
    visual,old=decide(profile,"pdf",*args)
    assert meta["mode"]=="text" and len(body["messages"][1]["content"])==1
    assert meta["tokens"]<old["tokens"]
    print("estimate, bytes",[(m["tokens"],len(db.dump(b).encode())) for m,b in ((old,visual),(meta,body))])

def test_local_validation():
    for ids in ([1],[2,1],[1,1]):
        with pytest.raises(ValueError):
            restore(dict(page=1,blocks=[dict(id=i,tex="中文") for i in ids]),["first","second"],None)
    obj=dict(page=2,blocks=[dict(id=1,tex="成本为 52",join="continue")])
    restore(obj,["costs are 25"],dict(id="P001-B04",rev=3))
    assert obj["uncertain"] and obj["blocks"][0]["prev"]=="P001-B04"

def test_mixed_local_workflow(tmp_path):
    fixture(tmp_path,2)
    file=tmp_path/"pdfs/1.pdf"
    with fitz.open(file) as src,fitz.open() as doc:
        article(doc.new_page(width=600,height=800))
        doc.insert_pdf(src,from_page=1,to_page=1)
        data=doc.tobytes()
    file.write_bytes(data)
    with db.connect(tmp_path) as con:
        con.execute("UPDATE papers SET sha256=?,byte_size=? WHERE id=1",(digest(data),len(data)))
    calls=[]
    async def respond(req):
        items=json.loads(req.content)["messages"][1]["content"]
        ctx=json.loads(items[0]["text"])
        calls.append(ctx["page"])
        if ctx["page"]==2:
            assert len(items)==2 and ctx["previous"]["id"]=="P001-B04"
            return reply(sample(2))
        assert len(items)==1 and ctx["manual"]=="costs=成本"
        return reply(dict(page=1,blocks=[dict(id=i,role="body",join="new_paragraph",
            tex="25 个地区的结果不能证明成本与网络稳定性存在因果关系。"*4) for i,_ in ctx["paragraphs"]]))
    async def run():
        cfg=config(tmp_path)
        worker=v.Visual(tmp_path,ModelConnections(settings=cfg),lambda:cfg,httpx.MockTransport(respond))
        state=await go(worker,"draft",terms="costs=成本")
        assert calls==[1,2] and state["draft"]["complete"],state["status"]
        assert state["rows"][0]["data"]["blocks"][0]["source"].startswith("The results")
        assert [r["mode"] for r in state["rows"]]==["text","pdf"]
    asyncio.run(run())

def test_local_inline_and_literal():
    obj=dict(page=1,blocks=[dict(id=1,tex="增幅为"),dict(id=2,tex="25% & 5_3",join="continue")])
    restore(obj,["the increase is","25% & 5_3"],None)
    v.validate(obj,1)
    assert obj["blocks"][1]["inline"]
    assert obj["blocks"][1]["tex"]==r"25\% \& 5\_3"

def test_non_thinking_is_limited_to_deepseek():
    from app.visual_input import payload
    profile=dict(model="deepseek-flash",base="https://api.deepseek.com",spec=Caps(context=64000,output=8192).model_dump())
    assert payload(profile,"text",[],{},False)[0]["thinking"]=={"type":"disabled"}
    assert payload(profile,"image",[],{},True)[0]["thinking"]=={"type":"disabled"}
    assert "thinking" not in payload(dict(profile,base="https://mock.example"),"text",[],{},False)[0]

@pytest.mark.parametrize("cancel,parallel",[(False,True),(True,True),(False,False)])
def test_parallel_limits_and_cancellation(tmp_path,cancel,parallel):
    fixture(tmp_path,4)
    file=tmp_path/"pdfs/1.pdf"
    with fitz.open() as doc:
        for _ in range(4):article(doc.new_page(width=600,height=800))
        data=doc.tobytes()
    file.write_bytes(data)
    with db.connect(tmp_path) as con:
        con.execute("UPDATE papers SET sha256=?,byte_size=? WHERE id=1",(digest(data),len(data)))
    active=set()
    seen=[]
    done=[]
    peak=0
    async def respond(req):
        nonlocal peak
        ctx=json.loads(json.loads(req.content)["messages"][1]["content"][0]["text"])
        n=ctx["page"]
        seen.append(n)
        active.add(n)
        peak=max(len(active),peak)
        if parallel and n in (2,3):assert ctx["before"] and ctx["after"]
        if not parallel:assert "before" not in ctx and "after" not in ctx
        if cancel and peak==3:asyncio.get_running_loop().call_soon(worker.stop,1)
        try:
            await asyncio.sleep(2 if cancel else (4-n)*.08)
        finally: active.remove(n)
        done.append(n)
        return reply(dict(page=n,blocks=[dict(id=i,role="body",tex="对25个地区的研究没有证明因果关系。"*4) for i,_ in ctx["paragraphs"]]))
    cfg=config(tmp_path)
    worker=v.Visual(tmp_path,ModelConnections(settings=cfg),lambda:cfg,httpx.MockTransport(respond))
    async def run():
        async def assemble(s,data,scope,changes=None):
            assert [row["data"]["page"] for row in s["rows"]]==[1,2,3,4]
        worker.assemble=assemble
        state=await go(worker,"draft",parallel=parallel)
        assert not worker.waiting and not active
        assert peak==(3 if parallel else 1)
        if cancel:
            assert sorted(seen)==[1,2,3] and not done
            assert [r["state"] for r in state["rows"]]==["结果未知"]*3+["未发送"]
        else:
            assert sorted(seen)==[1,2,3,4] and done[-1]==4
            assert all(r["state"]=="已完成" for r in state["rows"])
    asyncio.run(run())


def test_preserve_framed_table_and_continuation():
    from app.pdf.visual_tex import table_regions
    with fitz.open() as doc:
        p=doc.new_page()
        p.draw_rect((45,50,250,180))
        p.insert_text((50,204),"Table 7: A comparison of research methods")
        assert "7" in table_regions(p)
    first=sample(1)
    following=sample(2)
    following["blocks"].insert(0,dict(id="P002-B02",source="Table 7: test",role="table",tex="表",join="standalone"))
    blocks,warnings=combine([dict(page=i,state="已完成",rev=1,data=d) for i,d in enumerate([first,following],1)])
    assert not warnings and blocks[-2]["join"]=="continue"
    assert combine([dict(page=1,state="需要处理")])[0][0]["crop"]==[0,0,1,1]

def test_column_clip():
    from app.pdf.columns import columns
    with fitz.open() as doc:
        p=doc.new_page(width=600,height=800)
        article(p)
        assert len(columns(p)[0])==4
        p.insert_text((30,60),"PRIVATE",render_mode=3)
        assert not columns(p)

def test_tex_review_exact_coverage():
    ctx=dict(original=[2,4],snapshot="snapshot",index=[
        dict(id="P002-B01",rev=1,locked=False),dict(id="P004-B01",rev=3,locked=True)])
    obj=dict(original=[2,4],snapshot="snapshot",checked=["P002-B01","P004-B01"],uncertain=[],changes=[])
    assert v.check_review(ctx,obj)==obj
    for extra in (dict(checked=["P002-B01"]),dict(checked=list(reversed(obj["checked"]))),
                  dict(snapshot="stale"),dict(original=[2]),dict(changes=[
                      dict(id="P002-B01",op="replace",rev=1,tex=" ",reason="empty")])):
        with pytest.raises(ValueError):v.check_review(ctx,obj|extra)

def test_tex_review_with_source_only(tmp_path):
    data=fixture(tmp_path,1)
    calls=[]
    e=engine(tmp_path,calls)
    async def run():
        s=await go(e,"draft")
        draft=s["draft"]
        dest=artifact(tmp_path,1,draft["version"])
        (dest/"translation.pdf").rename(dest/"not-used.pdf")
        docs,ctx=v.review_material(tmp_path,s,data)
        assert len(docs)==1 and docs[0][0]=="original" and "chinese" not in ctx
        assert [i["tex"] for i in ctx["index"]]==[b["tex"] for b in sample(1)["blocks"]]
        assert all("source" not in i for i in ctx["index"])
        with db.connect(tmp_path) as con:
            con.execute("UPDATE visual_caps SET spec=?",(Caps(pdf=1,context=100000,output=10000).model_dump_json(),))
        s=await go(e,"review",review_mode="auto")
        assert s["review"] and calls[-1][1:3]==([1],0)
        (dest/"source.zip").write_bytes(b"corrupt")
        with pytest.raises(v.RequestError):e.quote(1,v.Options(action="review",review_mode="auto"))
        assert len(calls)==2
    asyncio.run(run())
