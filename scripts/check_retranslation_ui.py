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
        shot('confirmation'+str(len(invocations)))
        js("el('#workflow').value='draft';el('#workflow').dispatchEvent(new Event('input',{bubbles:true}))")
        wait("!el('#generate-submit').disabled")
        js("tap('#generate-submit')")
        wait("el('#pdf-panes').dataset.view==='compare' && el('#zh-pdf-image').naturalWidth>0",80)
        first=js("el('#zh-pdf-image').src")
        print("generated",first,flush=True)
        wait("el('#reader-actions summary')!=null",35)
        before_layout=len(invocations)
        with db.connect(root) as con:
            plan=json.loads(con.execute("select plan_json from tex_tasks").fetchone()[0])
            plan["items"][0]["issues"]=["FORMULA_STRUCTURE_UNCERTAIN"]
            con.execute("update tex_tasks set plan_json=?",(db.dump(plan),))
        js("tap('#reader-actions summary');tap('#reader-actions details button')")
        wait("el('#generate-dialog').open")
        js("""for(const i of doc().querySelectorAll('[data-limit]')){i.value=({context:1050000,output:128000})[i.dataset.limit]||'';i.dispatchEvent(new Event('input',{bubbles:true}))}""")
        wait("el('#layout-pages').textContent.includes('公式结构') && el('#translation-block').textContent.includes('请核对') && !el('#translation-block').textContent.includes('容量未知')")
        assert js("el('#generate-submit').disabled && !el('#layout-confirm').checked")
        js("el('#generate-submit').scrollIntoView({block:'end'})")
        time.sleep(.4)
        shot('blocked-layout')
        js("tap('#layout-confirm')")
        wait("!el('#generate-submit').disabled && el('#workflow').value==='full'")
        assert js("el('#layout-confirm').checked && el('#translation-block').textContent.includes('已核对')")
        js("el('#generate-submit').scrollIntoView({block:'end'})")
        time.sleep(.4)
        shot('checked-layout')
        js("tap('#layout-confirm')")
        wait("!el('#draft-alternative').hidden && el('#generate-submit').disabled")
        js("tap('#draft-alternative')")
        wait("el('#workflow').value==='draft' && !el('#generate-submit').disabled")
        assert len(invocations)==before_layout
        print("PASS layout acknowledgement, draft fallback, zero dispatch before submit",flush=True)
        shot('confirmation'+str(len(invocations)))
        wait("!el('#generate-submit').disabled")
        js("tap('#generate-submit')")
        wait("el('#pdf-version').options.length>=2 && el('#zh-pdf-image').naturalWidth>0",75)
        second=js("el('#zh-pdf-image').src")
        assert first!=second
        print("new default",second,flush=True)
        js("el('#pdf-version').selectedIndex=1;el('#pdf-version').dispatchEvent(new Event('change'))")
        wait("el('#zh-pdf-image').src.includes('/history/') && el('#zh-pdf-image').naturalWidth>0")
        assert first.split('/')[-2]==js("el('#zh-pdf-image').src.split('/').at(-2)")
        print("back to previous",flush=True)
        shot("history")
        count=len(invocations)
        js("navigate('/desktop/tasks')")
        wait("el('tr[data-task]')!=null")
        js("navigate('/desktop/papers/1')")
        time.sleep(1)
        assert count==len(invocations)
        bad.append(True)
        js("el('#pdf-version').selectedIndex=0;el('#pdf-version').dispatchEvent(new Event('change'));tap('#reader-actions summary');tap('#reader-actions details button')")
        wait("el('#generate-dialog').open")
        shot('confirmation'+str(len(invocations)))
        js("el('#workflow').value='draft';el('#workflow').dispatchEvent(new Event('input',{bubbles:true}))")
        wait("!el('#generate-submit').disabled")
        js("tap('#generate-submit')")
        wait("el('#reader-actions .translation-hint')?.textContent==='待继续'",65)
        assert js("el('#zh-pdf-image').src")==second
        js("navigate('/desktop/papers/1?focus=tex')")
        wait("el('#tex-progress')?.textContent.includes('全文重译')")
        wait("el('#tex-files button')?.textContent==='打开本次日志'")
        assert js("el('#tex-progress').textContent.includes('待修复')")
        shot("paused")
        js("tap('#tex-files button')")
        wait("el('#tex-files pre')?.textContent.includes('MISSING')")
        shot("diagnostics")
        bad.clear()
        before=len(invocations)
        js("""window.byName=(sel,label)=>[...doc().querySelectorAll(sel)].find(b=>b.textContent.includes(label));
            doc().defaultView.confirm=()=>true;byName('#tex-actions button','只重试失败').click()""")
        wait("el('#tex-progress').textContent.includes('已暂停') && el('#tex-progress').textContent.includes('待修复 0')",60)
        assert len(invocations)==before+1 and invocations[-1]==invocations[-2]
        shot("repaired")
        js("byName('#tex-rows button','校订本轮译文').click()")
        wait("!el('#tex-editor').hidden")
        js("el('#tex-editor-input').value='网络研究的分章翻译控制';tap('#tex-editor-form button')")
        wait("el('#tex-editor').hidden && el('#tex-rows').textContent.includes('网络研究的分章翻译控制')")
        js("byName('#tex-actions button','跳过异常').click()")
        wait("el('#tex-progress').textContent.includes('已暂停') && el('#tex-progress').textContent.includes('尚未发送 0')",60)
        assert sum(invocations[before:])==9
        shot("staged")
        print('PASS scoped repair, manual edit, remaining only',invocations[before:])
        print('PASS failure fallback and no paid transport',base,flush=True)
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
