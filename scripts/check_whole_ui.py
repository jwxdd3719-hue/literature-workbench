"""Synthetic PDF and a deterministic local transport for desktop tests only."""
import os,sys,json,time,threading,shutil,socket,traceback
from pathlib import Path
import webview,uvicorn,secrets

sys.path.insert(0,str(Path(__file__).resolve().parent.parent))
from app.desktop_server import desktop_app
base=Path(__file__).resolve().parent.parent/"tmp"
base=Path(os.environ["RC9_RUN"]) if os.getenv("RC9_RUN") else base/("synthetic-"+secrets.token_hex(3))
path=base/"profile"
path.mkdir(exist_ok=True,parents=True)
root=base/"library"

import hashlib,httpx
from app import desktop_server,db
from app.pdf.document import parse
from app.imports import persist
from app.config import Settings
from app.model_connections import ModelConnections
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"tests"))
from test_tex_tasks import paper_content,translated,model_reply
db.initialize(root)
source=root/"pdfs/1.pdf"
data=paper_content()
source.write_bytes(data)
with db.connect(root) as con:
    pid=persist(con,dict(original_name="synthetic.pdf",sha256=hashlib.sha256(data).hexdigest(),byte_size=len(data),id=-1),parse(source))
    con.execute("update papers set storage_state='ready' where id=?",(pid,))
invocations=[]
bad=[]
import asyncio
async def respond(request):
    data=json.loads(json.loads(request.content)["messages"][1]["content"])
    if "rows" in data:
        ids=[r["id"] for r in data["rows"] if r["target"]]
        if "understanding" not in data:
            invocations.append("understanding")
            obj=dict(notes=[dict(topic="领域",text="网络研究",ids=ids[:1])],terms=[])
        else:
            invocations.append("final")
            await asyncio.sleep(5)
            obj=dict(snapshot=data["snapshot"],approved=ids[1:-1],changes=[dict(id=ids[0],type="term",reason="统一标题中的专业术语",tex="网络研究的分章翻译控制")],uncertain=[dict(id=ids[-1],type="conclusion",reason="请核对原文结论的证据强度")])
        return httpx.Response(200,json=dict(choices=[dict(finish_reason="stop",message=dict(content=json.dumps(obj)))],usage=dict(prompt_tokens=1234,completion_tokens=218,total_tokens=1452)))
    parts=data["segments"]
    invocations.append(len(parts))
    if "tex" in parts[0]:
        return model_reply([dict(id=s['id'],issues=[]) for s in parts])
    if bad:
        return model_reply([])
    return model_reply([translated(s) for s in parts])
real=desktop_server.create_app
def isolated(settings,desktop,model_connections):
    safe=Settings(root,diagnostics_dir=base/"runs",doi_enabled=False,model_base_url="https://mock.example",model_name="test",model_api_key="fake")
    return real(safe,desktop=True,model_connections=ModelConnections(settings=safe),model_transport=httpx.MockTransport(respond))
desktop_server.create_app=isolated
(path/"profile.json").write_text(json.dumps(dict(library=str(root))),encoding="utf8")
def offline(event,args):
    if event=="socket.connect" and args[1][0] not in ("127.0.0.1","::1"): raise PermissionError("offline")
sys.addaudithook(offline)
token=secrets.token_urlsafe(32)
listener=socket.socket()
listener.bind(("127.0.0.1",0))
port=listener.getsockname()[1]
url=f"http://127.0.0.1:{port}"
server=uvicorn.Server(uvicorn.Config(desktop_app(path,token),access_log=False,host="127.0.0.1",port=port,http="h11",ws="none",loop="asyncio"))
thread=threading.Thread(target=server.run,kwargs={"sockets":[listener]},daemon=True)
thread.start()
while not server.started:time.sleep(.1)
window=webview.create_window("隔离验收",url+"/desktop/connect?session="+token,width=1350,height=900,hidden=False,text_select=True)
def js(s):
    return window.evaluate_js(s)
def wait(s,seconds=24):
    t=time.time()
    while time.time()-t<seconds:
        if js(s):return
        time.sleep(.2)
    raise RuntimeError(s+" "+str(js('document.body.innerText.slice(0,500)')))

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
def execute():
    try:

        wait("typeof navigate==='function'")
        js("""window.doc=()=>document.querySelector('main iframe:not([hidden])').contentDocument;
            window.el=s=>doc().querySelector(s);
            window.tap=s=>el(s).click();void 0""")
        js("navigate('/desktop/papers/1')")
        wait("el('#reader-actions button')?.textContent==='生成译文' && el('#pdf-image')?.naturalWidth>0")
        assert not invocations
        js("tap('#reader-actions button')")
        wait("el('#generate-dialog').open")
        wait("el('#generate-copy').innerText.includes('容量未知')")
        assert js("el('#generate-submit').disabled")
        shot("blocked")
        js("""window.setLimits=()=>{for(const i of doc().querySelectorAll('[data-limit]')){i.value=({context:1050000,output:128000})[i.dataset.limit]||'';i.dispatchEvent(new Event('input',{bubbles:true}))}};setLimits()""")
        wait("!el('#generate-submit').disabled")
        shot("full")
        js("tap('#generate-submit')")
        wait("el('.whole-start')!=null",90)
        print("pipeline",invocations,flush=True)
        assert invocations.count("final")==1 and invocations[0]=="understanding"
        js("navigate('/desktop/papers/1?focus=tex')")
        wait("el('.whole-grid')!=null")
        js("""window.byName=(sel,label)=>[...doc().querySelectorAll(sel)].find(b=>b.textContent.includes(label));
        el('#whole-panel').scrollIntoView({block:'center'})""")
        time.sleep(.5)
        shot("results")
        js("byName('.whole-list button','接受修改').click()")
        wait("el('#whole-content').innerText.includes('已采纳 1')")
        js("el('.whole-list').scrollTop=el('.whole-list').scrollHeight")
        shot("scroll")
        js("doc().querySelectorAll('.whole-list article:last-child button')[1].click()")
        wait("!!byName('#whole-content button','仅编译终审版')")
        js("byName('#whole-content button','仅编译终审版').click()")
        wait("!!byName('#whole-content button','切换终审版')",75)
        shot("versions")
        js("byName('#whole-content button','切换初译版').click()")
        time.sleep(1)
        js("byName('#whole-content button','切换终审版').click()")
        time.sleep(1)
        js("tap('.whole-list button')")
        wait("!el('#tex-dialog').open")
        js("tap('.whole-start')")
        wait("el('#generate-dialog').open")
        js("setLimits()")
        wait("!el('#generate-submit').disabled")
        shot("direct")
        js("tap('#generate-submit')")
        wait("el('#reader-actions .translation-hint')!=null")
        js("navigate('/desktop/tasks')")
        wait("el('tr[data-task]')!=null")
        wait("doc().body.innerText.includes('已发送 1/1')")
        shot("tasks")
        time.sleep(5)
        assert invocations.count("final")==2 and invocations.count("understanding")==1
        js("navigate('/desktop/settings')")
        wait("el('#settings .whole-models')!=null")
        shot("settings")
        print("PASS",invocations,flush=True)
    except Exception:
        traceback.print_exc()
        print(js("doc().body.innerText.slice(0,450)"),base)
        shot('error')
        errors.append(True)
    finally:
        window.destroy()
errors=[]
webview.start(execute,gui="edgechromium",storage_path=str(path/"webview"))
server.should_exit=True
thread.join(10)
sys.exit(bool(errors))
