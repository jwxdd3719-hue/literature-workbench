import assert from "node:assert/strict";
import {spawn} from "node:child_process";
import {mkdir, writeFile} from "node:fs/promises";
import http from "node:http";
import path from "node:path";
import {setTimeout as delay} from "node:timers/promises";
const [python,evidence] = process.argv.slice(2);
await mkdir(evidence,{recursive:true});

async function until(check, label, timeout=30000){
    const end=Date.now()+timeout;
    while(Date.now()<end){
        const result=await check();
        if(result)return result;
        await delay(175);
    }
    throw Error("Timeout: "+label);
}

async function launch(program){
    const socket=http.createServer();
    await new Promise(resolve=>socket.listen(0,"127.0.0.1",resolve));
    const port=socket.address().port;
    await new Promise(resolve=>socket.close(resolve));
    const child=spawn(program,["scripts/qa_workspace.py"],{stdio:"inherit",env:{...process.env,
        WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS:`--remote-debugging-port=${port}`,
        NO_PROXY:"localhost,127.0.0.1"}});
    try{
        const target=await until(async()=>{
            try{
                return (await (await fetch(`http://127.0.0.1:${port}/json/list`)).json())
                    .find(item=>item.type==="page"&&item.url.includes("/desktop"));
            }catch{return false}
        },"WebView2 DevTools target",45000);
        const ws=new WebSocket(target.webSocketDebuggerUrl);
        await new Promise((resolve,reject)=>{ws.addEventListener("open",resolve,{once:true});ws.addEventListener("error",reject,{once:true})});
        const pending=new Map();
        let id=0;
        ws.addEventListener("message",event=>{
            const reply=JSON.parse(event.data);
            if(reply.id&&pending.has(reply.id)){
                pending.get(reply.id)(reply);
                pending.delete(reply.id);
            }
        });
        const cdp=async(method,params={})=>{
            const key=++id;
            const result=await new Promise(resolve=>{
                pending.set(key,resolve);
                ws.send(JSON.stringify({id:key,method,params}));
            });
            if(result.error)throw Error(result.error.message);
            return result.result;
        };
        const js=async expression=>{
            const response=await cdp("Runtime.evaluate",{expression,awaitPromise:true,returnByValue:true});
            if(response.exceptionDetails)throw Error(response.exceptionDetails.exception?.description||response.exceptionDetails.text);
            return response.result.value;
        };
        const wait=(expression,label=expression)=>until(()=>js(expression).catch(()=>false),label);
        async function ready(){
            await wait("typeof navigate==='function'");
            await js(`window.doc=()=>document.querySelector('main iframe:not([hidden])')?.contentDocument;
            window.el=selector=>doc()?.querySelector(selector);
            window.tap=selector=>el(selector).click();
            window.inside=async (url,options)=>await (await doc().defaultView.fetch(url,options)).json();void 0`);
        }
        await ready();
        async function photo(name){
            const {data}=await cdp("Page.captureScreenshot",{format:"png"});
            await writeFile(path.join(evidence,name+".png"),Buffer.from(data,"base64"));
        }
        async function close(){
            const end=new Promise(resolve=>child.once("exit",resolve));
            await js("window.pywebview.api.close();void 0").catch(()=>{});
            ws.close();
            await Promise.race([end,delay(5000)]);
            if(child.exitCode===null)child.kill();
        }
        return {js,wait,photo,close,cdp,ready};
    }catch(error){
        child.kill();
        throw error;
    }

}
const t0=Date.now();
const {js,cdp,wait,photo,close,ready}=await launch(python);
try{
    await wait("!!el('.paper-link')");
    const metrics={coldMs:Date.now()-t0,scales:[]};
    if(process.argv.includes("--extra")) {
    for (const [key,url,ready] of [
        ["reader","/desktop/papers/57?read=compare","!!el('#zh-pdf-image')?.naturalWidth"],
        ["research","/desktop/research","!!el('#rs-tree button')"],
        ["tasks","/desktop/tasks","!!el('#tasks') && !el('#tasks').hidden"],
        ["settings","/desktop/settings","!!el('#settings nav button')"]
    ]) {
        await js("navigate("+JSON.stringify(url)+")");
        await wait(ready);
        for(const [w,h] of [[960,650],[1440,950]])for(const scale of [2,1.75,1.5,1.25,1]){
            await cdp("Emulation.setDeviceMetricsOverride",{width:Math.floor(w/scale),height:Math.floor(h/scale),deviceScaleFactor:scale,mobile:false});
            await delay(110);
            const data=await js("({width:innerWidth,height:innerHeight,dpr:devicePixelRatio,overflow:doc().documentElement.scrollWidth-innerWidth,pdfHeight:Math.min(el('#pdf-scroll')?.clientHeight,el('#zh-pdf-scroll')?.clientHeight)})");
            metrics.scales.push({key,w,h,...data});
            await photo(key+"-"+w+"-"+scale*100);
        }
        await writeFile(path.join(evidence,"extra.json"),JSON.stringify(metrics,null,2));
    }
    assert(metrics.scales.every(s=>s.overflow<=0 && (s.key!=="reader" || s.pdfHeight>=120)));
    } else {
    await js("tap('.paper-link')");
    await wait("el('#detail-title')?.textContent");
    for(const [w,h] of [[960,650],[1440,950]])for(const scale of [2,1.75,1.5,1.25,1]){
        await cdp("Emulation.setDeviceMetricsOverride",{width:Math.floor(w/scale),height:Math.floor(h/scale),deviceScaleFactor:scale,mobile:false});
        await delay(340);
        const data=await js("(()=>{const visible=a=>{const r=a.getBoundingClientRect();return r.width>0&&r.right<=innerWidth&&r.top>=0&&r.bottom<=doc().defaultView.innerHeight};return {width:innerWidth,height:innerHeight,dpr:devicePixelRatio,list:el('#library-table-wrap').clientHeight,overflow:doc().documentElement.scrollWidth-innerWidth,importVisible:[...doc().querySelectorAll('#library a[href=\"/import\"]')].some(visible)}})()");
        console.log(data);
        metrics.scales.push(data);
        await photo("library-"+w+"-"+scale*100);
    }
    await js("navigate('/desktop/papers/57?read=compare')");
    await wait("el('#zh-pdf-image')?.naturalWidth>0 && el('#pdf-image')?.naturalWidth>0");
    await wait("!!el('#zh-pdf-text span') && !!el('#pdf-text span')");
    await js("tap('#pdf-next');tap('#zh-pdf-zoom-in')");
    await wait("el('#pdf-text')?.textContent.includes('2')");
    await photo("reader");
    metrics.pdf=await js("doc().defaultView.performance.getEntriesByType('resource').filter(e=>e.name.includes('/pdf/pages/')||e.name.includes('/text?page=')||e.name.includes('/image?page=')).map(e=>[e.name.slice(location.origin.length), Math.round(e.duration)])");
    assert(await js("el('#zh-pdf-page').value==='1' && el('#pdf-page').value==='2' && el('#zh-pdf-zoom').textContent==='125%' && el('#pdf-zoom').textContent==='100%'"));
    await js("navigate('/desktop/research')");
    await wait("!!el('#rs-tree button')");
    await js("tap('#rs-tree button')");
    await wait("!!el('#rs-attrs input')");
    await photo("research");
    metrics.draft=await js(`(()=>{
        const field=()=>el('#rs-attrs input');
        field().value="草稿";field().dispatchEvent(new Event('input',{bubbles:true}));
        const nodes=doc().querySelectorAll('#rs-tree button');
        nodes[1].click();nodes[0].click();
        return field().value==="草稿"&&doc().defaultView.unsavedOrg();
    })()`);
    await js("navigate('/desktop/tasks')");
    await wait("!!el('#tasks') && !el('#tasks').hidden");
    await delay(440);
    await photo("tasks");
    await js("navigate('/desktop')");
    await js("tap('#library-rows input')");
    await js("navigate('/desktop/settings')");
    await wait("!!el('#settings nav button')");
    await js(`(async()=>{
        const {library}=await inside('/desktop/api/status');
        const file=library.slice(0,-'library'.length)+'workspace-backup.zip';
        doc().querySelectorAll('#settings nav button')[2].click();
        el('#backup-path').value=file;
        tap('#backup-form button.primary');
    })()`);
    await wait("el('#notice').textContent.includes('SHA-256')");
    await js("navigate('/desktop/research')");
    metrics.backupDraft=await js("el('#rs-attrs input').value==='草稿'");
    await js("doc().defaultView.location.reload()");
    await wait("el('#rs-attrs input')?.value==='草稿'");
    metrics.restoredDraft=true;
    await js("navigate('/desktop')");
    await wait("el('#library-rows input')?.checked");
    await js("tap('#library-rows input'); tap('#toggle-detail')");
    await wait("inside('/api/v1/research').then(tree=>tree.layout.hidden===true)");
    await js("tap('#toggle-detail')");
    await wait("inside('/api/v1/research').then(tree=>tree.layout.hidden===false)");
    metrics.backupLayout=true;
    await delay(1200);
    const requests=()=>js("doc().defaultView.performance.getEntriesByType('resource').filter(e=>e.name.endsWith('/workspace-detail')||e.name.endsWith('/reading')).length");
    const initial=await requests();
    await delay(60000);
    metrics.idleDetailRequests=await requests()-initial;
    await js("tap('#library-rows input');tap('#next-list')");
    await wait("el('#list-page').textContent.startsWith('51')");
    await js("tap('#library-rows input')");
    metrics.crossPage=await js("el('#batch-count').textContent.includes('2 篇')");
    await js("doc().defaultView.confirm=()=>false; el('#search').value='测试'; tap('#library-filter button')");
    await delay(250);
    metrics.cancelFilter=await js("el('#batch-count').textContent.includes('2 篇') && !el('#search').value");
    await js("doc().defaultView.confirm=()=>true; el('#search').value='找不到'; tap('#library-filter button')");
    await wait("!el('#empty-state').hidden");
    metrics.chips=await js("!!el('#active-filters button')");
    await js("tap('#active-filters button')");
    await wait("!!el('.paper-link') && el('#search').value===''");
    metrics.removedChip=true;
    await js("tap('#more-filters'); el('#translation-filter').value='available'; el('#translation-filter').dispatchEvent(new Event('change'))");
    await wait("el('#analyze-filter').textContent.includes(' 1 篇')");
    await js("tap('#library-rows input')");
    await photo("scope");
    if (process.env.QA_WORKBENCH_EXE) {
        metrics.release=await js("inside('/desktop/api/status').then(s=>s.release)");
        assert.equal(metrics.release.candidate, "RC8");
        const previous=await js("inside('/api/v1/research').then(s=>s.session)");
        await js("navigate('/desktop/settings')");
        await wait("!!el('#model-config')");
        await js(`doc().querySelector('#settings nav button').click();
            el('#model-connection-name').value='Isolated';
            el('#base-url').value='http://127.0.0.1:9999/v1';
            el('#model-names').value='offline';
            el('#model-config').requestSubmit();void 0`);
        await wait("el('#notice').textContent.includes('模型连接已保存')");
        await wait("inside('/api/v1/research').then(s=>s.session!=="+JSON.stringify(previous)+")");
        await js("navigate('/desktop/research')");
        await wait("el('#rs-attrs input')?.value==='草稿'");
        metrics.modelReloadDraft=true;
        await js("navigate('/desktop/settings')");
        const oldKey=await js("inside('/api/v1/research').then(s=>s.session)");
        await js(`(async()=>{
            window.confirm=()=>true;
            const {library}=await inside('/desktop/api/status');
            doc().querySelectorAll('#settings nav button')[1].click();
            el('#library-path').value=library+'-new';
            tap('#open-library button[value=create]');
        })()`);
        await until(()=>js("typeof doc==='undefined' && typeof navigate==='function'").catch(()=>false),"library reload");
        await ready();
        await wait("inside('/desktop/api/status').then(s=>s.library?.endsWith('-new'))");
        metrics.staleStatus=await js(`fetch('/api/v1/papers/1/archive',{method:'PATCH',
            headers:{'Content-Type':'application/json','X-Library-Session':${JSON.stringify(oldKey)}},
            body:'{"archived":true}'}).then(r=>r.status)`);
        assert.equal(metrics.staleStatus,409);
        await photo("empty");
    }
    console.log(metrics);
    await writeFile(path.join(evidence,"metrics.json"),JSON.stringify(metrics,null,2));
    assert(metrics.scales.every(s=>s.importVisible&&s.list>=90&&s.overflow<=0));
    assert(metrics.draft && metrics.chips && metrics.crossPage && metrics.cancelFilter && metrics.backupDraft);
    assert.equal(metrics.idleDetailRequests,0);
    }
}finally{await close()}

