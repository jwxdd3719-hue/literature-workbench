"""Synthetic PDF and a deterministic local transport for desktop tests only."""
import os,sys,json,time,threading,shutil,socket,traceback
from pathlib import Path
import webview,uvicorn,secrets

sys.path.insert(0,str(Path(__file__).resolve().parent.parent))
from app.desktop_server import desktop_app
base=Path(__file__).resolve().parent.parent/"tmp"
base=base/("synthetic-"+secrets.token_hex(3))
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
db.initialize(root)
source=root/"pdfs/1.pdf"
data=paper_content()
source.write_bytes(data)
with db.connect(root) as con:
    pid=persist(con,dict(original_name="synthetic.pdf",sha256=hashlib.sha256(data).hexdigest(),byte_size=len(data),id=-1),parse(source))
    con.execute("update papers set storage_state='ready' where id=?",(pid,))
invocations=[]
bad=[]
def respond(request):
    parts=json.loads(json.loads(request.content)["messages"][1]["content"])["segments"]
    invocations.append(len(parts))
    if "tex" in parts[0]:
        return model_reply([dict(id=s['id'],issues=[]) for s in parts])
    if bad:
        return model_reply([])
    return model_reply([translated(s) for s in parts])
real=desktop_server.create_app
def isolated(settings,desktop,model_connections):
    return real(settings,desktop=True,model_connections=model_connections,model_transport=httpx.MockTransport(respond))
from test_tex_model_connections import MemoryProfile
profile=MemoryProfile(path)
profile.update(library=str(root))
profile.connections.save("legacy-default",name="DeepSeek 模拟",base_url="https://first.test/v1",models=["deepseek-flash","deepseek-pro"],key="")
profile.connections.save(None,name="OpenAI 模拟",base_url="https://second.test/v1",models=["gpt-5-mini"],key="fixture")
desktop_server.DesktopProfile=lambda path:profile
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
        wait("el('#primary-model')?.options.length===3")
        js("""window.choose=(id,i)=>{const s=el(id);s.selectedIndex=i;s.dispatchEvent(new s.ownerDocument.defaultView.Event('change'))};choose('#primary-model',1)""")
        wait("!el('#primary-model').disabled && el('#primary-model').selectedIndex===1")
        js("choose('#translation-model',2)")
        wait("!el('#translation-model').disabled && el('#translation-model').selectedIndex===2")
        assert profile.settings(root).model_name=="deepseek-pro"
        assert profile.connections.bindings()[0].model=="gpt-5-mini"
        js("doc().defaultView.location.reload()")
        wait("el('#primary-model')?.selectedIndex===1 && el('#translation-model')?.selectedIndex===2")
        time.sleep(1)
        shot("roles")
        js("navigate('/desktop/papers/1')")
        wait("el('#reader-actions button')?.textContent==='生成译文' && el('#pdf-image')?.naturalWidth>0")
        js("tap('#reader-actions button')")
        wait("el('#generate-dialog').open && el('#generate-copy').textContent.includes('gpt-5-mini')")
        shot("preview")
        assert not invocations
        print("PASS",base,flush=True)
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
