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
from test_visual import fixture,mock
fixture(root,7)
invocations=[]
real=desktop_server.create_app
def isolated(settings,desktop,model_connections):
    safe=Settings(root,diagnostics_dir=base/"runs",doi_enabled=False,model_base_url="https://mock.example",model_name="test",model_api_key="fake")
    return real(safe,desktop=True,model_connections=ModelConnections(settings=safe),model_transport=mock(invocations,long=True))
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
        if js("Boolean("+s+")"):return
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
        wait("el('#library-rows tr') && !el('#library').hidden")
        def check_view(name):
            print("checking",name,flush=True)
            time.sleep(.35)
            assert js("doc().documentElement.scrollWidth<=doc().documentElement.clientWidth+1"), name
            shot(name)
        check_view("library")
        js("tap('#library-model summary')")
        assert js("el('#primary-model').getBoundingClientRect().height>0")
        js("tap('#library-model summary');tap('#more-filters')")
        assert js("el('#field-filters').getBoundingClientRect().height>0")
        js("tap('#more-filters');tap('#library-rows input')")
        wait("!el('#batch-count').parentElement.hidden")
        js("tap('#library-rows input');navigate('/desktop/research')")
        wait("el('#research') && !el('#research').hidden && el('#rs-auto-status').dataset.state")
        check_view("research")
        js("tap('.automatic-details summary')")
        assert js("el('#rs-auto-usage').getBoundingClientRect().height>0")
        print("opening exports",flush=True)
        js("navigate('/desktop/exports')")
        wait("el('.container .page-head')")
        check_view("exports")
        js("navigate('/import')")
        wait("document.querySelector('dialog iframe:not([hidden])')?.contentDocument?.getElementById('files')")
        shot("import")
        js("document.querySelector('dialog').close();navigate('/desktop/papers/1')")

        wait("el('#visual-open') && el('#pdf-image')?.naturalWidth>0")
        check_view("reader")
        js("tap('#visual-open')")
        assert js("!el('#visual-dialog') && !el('#generate-dialog')")
        wait("el('#visual-open').disabled")
        shot("running")
        wait("!el('#read-compare').hidden",145)
        assert len(invocations)==7
        js("tap('#toggle-notes')")
        wait("el('#reader-notes').innerText.includes('编辑笔记')")
        js("""window.noteClick=label=>[...el('#reader-notes').querySelectorAll('button')].find(b=>b.textContent===label).click();
              noteClick('编辑笔记');el('textarea[aria-label=研究问题]').value='编辑保存测试';noteClick('保存修改')""")
        wait("el('#reader-notes').innerText.includes('编辑保存测试')")
        shot("notes")
        js("tap('#toggle-notes')")
        js("tap('#read-compare')")
        wait("el('#zh-pdf-image')?.naturalWidth>0",45)
        js("""window.change=(s,v)=>{let x=el(s);x.value=v;x.dispatchEvent(new Event('change'))};
         change('#pdf-page',5);tap('#pdf-zoom-in');change('#zh-pdf-page',8)""")
        time.sleep(2)
        js("el('#pdf-query').value='Study';tap('#pdf-find')")
        wait("el('#pdf-matches').innerText.length>0")
        assert js("el('#zh-pdf-page').value==8 && el('#zh-pdf-zoom').innerText==='100%'")
        js("el('#zh-pdf-query').value='节点';tap('#zh-pdf-find')")
        wait("el('#zh-pdf-matches').innerText.length>0")
        js("change('#pdf-page',5);change('#zh-pdf-page',8)")
        time.sleep(2)
        js("el('#pdf-scroll').scrollTop=90;el('#zh-pdf-scroll').scrollTop=120")
        time.sleep(1)
        check="el('#pdf-page').value==5 && el('#pdf-zoom').innerText==='125%' && el('#zh-pdf-page').value==8 && el('#zh-pdf-zoom').innerText==='100%'"
        wait(check)
        shot("compare")
        js("tap('#read-original');tap('#read-compare')")
        wait(check)
        time.sleep(1)
        js("window.oldReader=doc();doc().location.reload()")
        wait("doc()!==oldReader && !!el('#visual-open') && el('#pdf-image')?.naturalWidth>0",60)
        wait("el('#pdf-page')?.value==5 && el('#pdf-zoom')?.innerText==='125%'",45)
        js("tap('#read-compare')")
        wait(check)
        shot("restored")
        assert len(invocations)==7
        js("change('#pdf-page',7);change('#zh-pdf-page',Number(el('#zh-pdf-page').max))")
        wait("el('#pdf-page').value==7 && el('#zh-pdf-page').value==el('#zh-pdf-page').max && el('#zh-pdf-page').max!=7")
        time.sleep(2)
        shot("ends")
        js("navigate('/desktop/tasks')")
        wait("el('#tasks .visual summary')!=null")
        js("tap('#tasks .visual summary')")
        wait("el('#task-empty').hidden && el('#tasks .visual button')?.innerText.includes('synthetic.pdf')")
        check_view("tasks")
        js("change('#task-type','visual')")
        assert js("!el('#tasks .visual').hidden && el('#task-empty').hidden")
        js("tap('#task-deleted')")
        wait("el('#tasks .visual').hidden")
        js("tap('#task-current');change('#task-type','')")
        wait("!el('#tasks .visual').hidden")
        time.sleep(5.2)
        assert js("el('#tasks details.visual').open")
        js("navigate('/desktop/settings')")
        wait("el('.whole-models .visual summary')!=null")
        js("tap('#settings nav button:nth-child(2)')")
        assert js("!el('#translation-settings').hidden && el('#model-config').closest('section').hidden")
        shot("translation-settings")
        js("tap('.whole-models .visual summary')")
        wait("el('.visual .vgrid')!=null")
        js("el('.visual .vgrid').scrollIntoView({block:'center'})")
        time.sleep(.5)
        shot("settings")
        print("PASS",invocations,flush=True)
    except Exception:
        traceback.print_exc()
        print(js("JSON.stringify([el('#zh-pdf-image')?.src,el('#pdf-version')?.value,doc().defaultView.performance.getEntriesByType('resource').filter(x=>x.name.includes('/reading/')).slice(-8).map(x=>[x.name,x.responseStatus])])"))
        print(js("doc().body.innerText.slice(-700)"),base)
        shot('error')
        errors.append(True)
    finally:
        window.destroy()
errors=[]
webview.start(execute,gui="edgechromium",storage_path=str(path/"webview"))
server.should_exit=True
thread.join(10)
sys.exit(bool(errors))
