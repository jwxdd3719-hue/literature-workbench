import json,os,platform,sqlite3,sys,tempfile,time
from contextlib import contextmanager
from pathlib import Path
from fastapi import FastAPI
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from app import db,research,library

def summary(times):
    return {"first_ms":times[0],"p95_ms":sorted(times[1:])[28],"warm_ms":times[1:]}


def measure(fn):
    times=[]
    for j in range(31):
        start=time.perf_counter()
        fn()
        times.append(round(1000*(time.perf_counter()-start),2))
    return summary(times)


def desktop_timings(root):
    import secrets
    import socket
    import threading
    from dataclasses import replace
    import httpx
    import uvicorn
    import webview
    from app import desktop_server
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"tests"))
    from test_tex_model_connections import MemoryProfile

    attempts=[]
    def reject(request):
        attempts.append(1)
        raise RuntimeError("unexpected service call")
    def offline(event,args):
        allow={"127.0.0.1","::1","localhost",None}
        if (event=="socket.connect" and args[1][0] not in allow
                or event=="socket.getaddrinfo" and args[0] not in allow):
            raise PermissionError("offline")
    sys.addaudithook(offline)
    profile_dir=root/"profile"
    profile_dir.mkdir()
    profile=MemoryProfile(profile_dir)
    profile.update(library=str(root.resolve()))
    desktop_server.DesktopProfile=lambda _:profile
    create=desktop_server.create_app
    def isolated(settings,desktop,model_connections):
        transport=httpx.MockTransport(reject)
        service=create(replace(settings,doi_enabled=False), desktop=desktop,
                       model_connections=model_connections,model_transport=transport,crossref_transport=transport)
        service.state.discovery.transport=transport
        return service
    desktop_server.create_app=isolated
    token=secrets.token_urlsafe(32)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1",0))
        port=listener.getsockname()[1]
        server=uvicorn.Server(uvicorn.Config(desktop_server.desktop_app(profile_dir,token),access_log=False,
            log_level="warning",host="127.0.0.1",port=port,http="h11",ws="none",loop="asyncio"))
        thread=threading.Thread(target=server.run,kwargs={"sockets":[listener]},daemon=True)
        thread.start()
        deadline=time.monotonic()+20
        while thread.is_alive() and not server.started and time.monotonic()<deadline:
            time.sleep(.1)
        assert server.started
        window=webview.create_window("RC2 合成库性能验收",
            f"http://127.0.0.1:{port}/desktop/connect?session={token}",width=1440,height=950)
        recorded=[]
        def run():
            try:
                done=threading.Event()
                def receive(result):
                    recorded.append(result)
                    done.set()
                window.evaluate_js("""(async()=>{
                    const frame=()=>document.querySelector('main iframe:not([hidden])');
                    const doc=()=>frame()?.contentDocument;
                    const rows=()=>doc()?.querySelector('#library-rows');
                    const ready=()=>doc()?.querySelectorAll('#subjects button').length===1010&&rows().children.length===50;
                    const frameTick=()=>new Promise(done=>requestAnimationFrame(done));
                    async function wait(test){
                        const start=performance.now();
                        while(!test()){
                            if(performance.now()-start>15000)throw Error('等待界面更新超时');
                            await frameTick();
                        }
                        await frameTick();await frameTick();
                    }
                    const result={tree:[],filtered:[],detail:[],devicePixelRatio};
                    try{
                        await wait(ready);
                        for(let i=0;i<31;i++){
                            const old=doc(), start=performance.now();
                            frame().contentWindow.location.reload();
                            await wait(()=>doc()!==old&&ready());
                            result.tree.push(performance.now()-start);
                        }
                        for(let i=0;i<31;i++){
                            const previous=rows().firstElementChild, start=performance.now();
                            doc().querySelector('#subjects summary button').click();
                            await wait(()=>rows().firstElementChild!==previous&&rows().children.length===50);
                            result.filtered.push(performance.now()-start);
                        }
                        for(let i=0;i<31;i++){
                            const row=rows().children[i%2], expected=row.dataset.paper, start=performance.now();
                            row.click();
                            await wait(()=>doc().querySelector('#detail-reader').href.includes('/'+expected+'?')&&
                                !doc().querySelector('#detail-content').hidden);
                            result.detail.push(performance.now()-start);
                        }
                        return result;
                    }catch(error){return {error:String(error)}}
                })()""",callback=receive)
                if not done.wait(240):
                    recorded.append({"error":"WebView2 performance timeout"})
            finally:
                window.destroy()
        try:
            webview.start(run,gui="edgechromium",private_mode=True)
        finally:
            server.should_exit=True
            thread.join(15)
        assert recorded and not recorded[0].get("error"),recorded
        assert not attempts
        return {key:summary([round(n,2) for n in recorded[0][key]]) for key in ("tree","filtered","detail")} | {
            "device_pixel_ratio":recorded[0]["devicePixelRatio"],"model_requests":0,"search_requests":0}

with tempfile.TemporaryDirectory(dir="tmp") as work:
    root=Path(work)
    db.initialize(root)
    with db.connect(root) as c:
        research.publish(c,{},dict(rows=[dict(path=[f"D{d}",f"T{t}"]) for d in range(10) for t in range(100)]))
        c.execute("""WITH RECURSIVE seq(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM seq WHERE n<10000)
            INSERT INTO papers(id,original_name,pdf_relpath,sha256,byte_size,page_count,title,authors_json,
            author_keywords_json,field_states_json,parser_version,parse_state,storage_state,archived_at)
            SELECT n,n,n,printf('%064x',n),100,1,'Fixture '||n,'[]','[]','{}','test','ready','ready',
            CASE WHEN n%23=0 THEN CURRENT_TIMESTAMP END FROM seq""")
        topics=[r[0] for r in c.execute("SELECT id FROM research_nodes WHERE level=1 ORDER BY parent,name")]
        c.executemany("INSERT INTO research_links VALUES(?,?,1,?,1)",((n,topics[(n+101*k)%1000],"related" if k else "core")
            for n in range(1,10001) for k in range(5)))
        domain=c.execute("SELECT id FROM research_nodes WHERE level=0 LIMIT 1").fetchone()[0]
        plan=[r[-1] for r in c.execute("EXPLAIN QUERY PLAN SELECT paper FROM research_links WHERE topic=?",(topics[0],))]
        assert not c.execute("PRAGMA foreign_key_check").fetchall()
    app=FastAPI()
    research.mount(app,root,"/test")
    read=next(x.endpoint for x in app.routes if x.path=="/test/research" and "GET" in x.methods)
    def query():
        result=library.list_papers(root,workspace=True,research_filter=json.dumps({"topics":[domain]}))
        assert result["total"]==read_count
        assert len({row["id"] for row in result["items"]})==len(result["items"])==50
    read_count=read()["counts"][domain]
    statements=[]
    original=research.connect
    @contextmanager
    def trace(path):
        with original(path) as connection:
            connection.set_trace_callback(statements.append)
            yield connection
    research.connect=library.connect=trace
    try:
        read()
        query()
    finally:
        research.connect=library.connect=original
    plans={}
    with original(root) as connection:
        connection.create_function("has_pdf",2,lambda *_:False)
        for sql in statements:
            category = ("tree" if "WITH RECURSIVE ancestors" in sql and "SELECT id FROM papers" in sql else
                        "scope_counts" if "WITH RECURSIVE ancestors" in sql else
                        "page" if "FROM papers p WHERE" in sql and "LIMIT 50" in sql and "ORDER BY" in sql else None)
            if category:
                plans[category]=[r[-1] for r in connection.execute("EXPLAIN QUERY PLAN "+sql)]
    data=dict(machine=platform.platform(),cpu=os.environ.get("PROCESSOR_IDENTIFIER",platform.processor()),
        logical_cpus=os.cpu_count(),sqlite=sqlite3.sqlite_version,index_plan=plan,plans=plans,count=read_count,
        papers=10000,assignments=50000,topics=1000,page_size=50,
        tree=measure(read),filtered=measure(query),detail=measure(lambda:library.workspace_detail(root,1)))
    if "--desktop" in sys.argv:
        data["desktop"]=desktop_timings(root)
    print(json.dumps(data,indent=2))

