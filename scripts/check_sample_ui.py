"""Synthetic PDF and a deterministic local transport for desktop tests only."""
import os,sys,json,time,threading,shutil,socket,traceback
from pathlib import Path
import webview,uvicorn,secrets

sys.path.insert(0,str(Path(__file__).resolve().parent.parent))
from app.desktop_server import desktop_app
from check_recovery import Local, mock
from app import desktop_server,db
from app.config import Settings
import httpx
from test_tex_tasks import model_reply

base=Path(sys.argv[1]).resolve()
path=base/"profile"
root=base/"library"
restart="--restart" in sys.argv
if not restart:
    path.mkdir(parents=True)
    shutil.copytree(Path(sys.argv[2]).resolve(),root)
    (path/"profile.json").write_text(json.dumps(dict(library=str(root))),encoding="utf8")
with db.connect(root) as con:
    pid=next(r["paper_id"] for r in con.execute("select * from tex_tasks") if "procurement networks" in json.loads(r["plan_json"])["title"].lower())
invocations=[]
def respond(request):
    parts=json.loads(json.loads(request.content)["messages"][1]["content"])["segments"]
    invocations.append(len(parts))
    return model_reply([mock(s) for s in parts])
real=desktop_server.create_app
def isolated(settings,desktop,model_connections):
    return real(Settings(root,doi_enabled=False),desktop=True,model_connections=Local(),model_transport=httpx.MockTransport(respond))
desktop_server.create_app=isolated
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
        if restart:
            wait("el('#pdf-image')?.naturalWidth>0 && el('#pdf-page')?.value==='3'")
            shot("restored")
            print("restored page 3")
        else:
            js(f"navigate('/desktop/papers/{pid}?read=zh')")
            wait("el('#zh-pdf-image')?.naturalWidth>0 && el('#reader-actions summary')!=null")
            js("tap('#reader-actions summary')")
            time.sleep(.4)
            shot("menu")
            js("tap('#reader-actions details button')")
        if restart:
            js(f"navigate('/desktop/papers/{pid}?focus=tex')")
        wait("el('#tex-fill-missing')!=null")
        time.sleep(.4)
        shot("reopened" if restart else "repair")
        assert not invocations
        if restart:
            assert "141 / 262" in js("el('#tex-progress').textContent")
        else:
            js("doc().defaultView.confirm=msg=>{window.promptText=msg;return false};tap('#tex-sample')")
            wait("window.promptText?.includes('4 段')")
            print(js("window.promptText"))
            assert not invocations
            js("doc().defaultView.confirm=()=>true;tap('#tex-sample');tap('#tex-sample')")
            wait("el('#tex-progress').textContent.includes('141 / 262')",60)
            assert invocations==[4]
            time.sleep(.4)
            shot("saved")
            js("tap('#tex-dialog [data-dismiss]')")
            time.sleep(.5)
            shot("tasks")
            js(f"navigate('/desktop/papers/{pid}?page=3')")
            wait("el('#pdf-page')?.value==='3' && el('#pdf-image').naturalWidth>0")
            time.sleep(2)
        print("PASS",invocations)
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
