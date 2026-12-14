"""Exercise the 2.0 acceptance fixture via a disposable copy and loopback-only service."""
import os,sys,json,time,threading,shutil,socket,traceback
from pathlib import Path
import webview,uvicorn,secrets

sys.path.insert(0,str(Path(__file__).resolve().parent.parent))
from app.desktop_server import desktop_app
base=Path(__file__).resolve().parent.parent/"tmp"
if len(sys.argv) != 2:
    raise SystemExit("Pass a restored QA fixture directory. Do not point this test at a live library.")
fixture = Path(sys.argv[1]).resolve(strict=True)
if not (fixture/"library.sqlite3").is_file() or (fixture/"instance.lock").exists():
    raise SystemExit("A freshly restored, unused QA copy is required.")
base = base/("reader-"+secrets.token_hex(3))
path = base/"profile"
path.mkdir(exist_ok=False, parents=True)
root = base/"library"
shutil.copytree(fixture,root)
print("QA",base,flush=True)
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
        js("navigate('/desktop')")
        wait("el('.paper-link')!=null")
        js("""tap('tr[data-paper="3"] .paper-link')""")
        wait("el('#detail-zh')?.textContent==='查看译文'")
        shot("library")
        js("tap('#detail-actions summary')")
        shot("more")
        js("tap('#detail-actions details button')")
        wait("el('#generate-dialog').open")
        shot("confirm")
        js("tap('#generate-dialog button');tap('#detail-zh')")
        wait("el('#zh-pdf-image')?.naturalWidth>0")
        time.sleep(1)
        js("tap('#read-zh')")
        wait("el('#pdf-panes').dataset.view==='translation'")
        js("tap('#read-original')")
        wait("el('#pdf-panes').dataset.view==='original'")
        js("tap('#read-compare')")
        wait("el('#pdf-panes').dataset.view==='compare'&&el('#zh-pdf-image').naturalWidth>0")
        js("el('#pdf-version').value='published';el('#pdf-version').dispatchEvent(new Event('change'))")
        wait("el('#zh-pdf-image').src.includes('published')&&el('#zh-pdf-image').naturalWidth>0")
        js("el('#pdf-version').value='draft';el('#pdf-version').dispatchEvent(new Event('change'))")
        wait("el('#zh-pdf-image').src.includes('draft')&&el('#zh-pdf-image').naturalWidth>0")
        time.sleep(1)
        shot("reader")
        print('reader',js("el('.reader-actions').innerText"),flush=True)
        js("tap('#reader-actions summary');tap('#reader-actions details button')")
        wait("el('#generate-dialog').open")
        js("tap('#generate-dialog button');navigate('/desktop/tasks')")
        wait("el('#task-groups tbody tr')!=null")
        shot("tasks")
        js("""tap('tr[data-task="tex:1"] button')""")
        wait("el('#tex-dialog').open&&el('#tex-progress').textContent.length>1")
        shot("advanced")
        js("tap('#tex-dialog [data-dismiss]')")
        js("el('#tasks-recent').parentElement.open=true;tap('#tasks-recent + div tbody input');tap('#tasks-recent + div tbody tr:nth-child(2) input');tap('#task-batch')")
        wait("el('#remove-dialog').open")
        shot("remove")
        js("tap('#remove-confirm')")
        wait("el('#notice').textContent.includes('已移到')")
        js("tap('#task-deleted')")
        wait("doc().querySelectorAll('#tasks-deleted + div tbody tr').length===2")
        shot("deleted")
        js("tap('#tasks-deleted + div .record-action')")
        wait("doc().querySelectorAll('#tasks-deleted + div tbody tr').length===1")
        js("tap('#tasks-deleted + div thead input');tap('#task-batch')")
        wait("!el('#task-empty').hidden && el('#task-empty').textContent.includes('没有已删除')")
        js("tap('#task-current')")
        wait("el('#tasks-recent + div tbody tr')!=null")
        js("tap('#tasks-recent + div .record-action')")
        wait("el('#remove-dialog').open")
        js("tap('#remove-confirm')")
        wait("el('#notice').textContent.includes('已移到')")
        js("tap('#task-deleted')")
        wait("el('#tasks-deleted + div .record-action')!=null")
        js("tap('#tasks-deleted + div .record-action')")
        wait("!el('#task-empty').hidden&&el('#task-empty').textContent.includes('没有已删除')")
        js("navigate('/desktop/papers/4')")
        wait("el('#reader-actions button')?.textContent==='生成译文'")
        wait("el('#pdf-image').naturalWidth>0")
        shot('no-pdf')
        js("tap('#reader-actions button')")
        wait("el('#generate-dialog').open")
        js("tap('#generate-dialog button')")
        js("navigate('/desktop')")
        wait("el('#detail-zh')?.textContent==='查看译文'")
        print('PASS',flush=True)
    except Exception:
        traceback.print_exc()
        print(js("doc().body.innerText.slice(0,340)"))
        shot('error')
        errors.append(True)
    finally:
        window.destroy()
errors=[]
webview.start(execute,gui="edgechromium",storage_path=str(path/"webview"))
server.should_exit=True
thread.join(10)
sys.exit(bool(errors))
