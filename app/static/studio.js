import {request,button,node} from "./desktop-common.js";
import "./bridge.js";
if (parent!==window) {
    window.visibleInterval=(fn,ms)=>setInterval(()=>{if(!frameElement.hidden && !frameElement.closest("dialog:not([open])"))fn()},ms);
    await import("./desktop.js");
} else {
    document.body.innerHTML=`<header><strong>文献工作台</strong><button data-id="library">文献库</button><nav></nav><select aria-label="打开的论文"></select><button data-id="research">研究管理</button><button data-id="tasks">后台任务</button><button data-id="exports">导出记录</button><button data-id="settings">设置</button></header><main></main><dialog><button>关闭　×</button></dialog><output hidden></output>`;
    document.body.className="studio";
    boot().catch(report);
}
function report(e){const out=document.querySelector("output");out.hidden=false;out.textContent=e.message;out.onclick=()=>out.hidden=true}
async function boot(){
    const status=await request("/desktop/api/status?view=activity"), library=status.library;
    const taskButton = document.querySelector('header [data-id="tasks"]');
    function showActivity(data) {
        const counts = data?.task_counts;
        if (!counts) {
            taskButton.textContent = "后台任务 · ?";
            taskButton.title = "任务状态更新失败，点击查看";
            return;
        }
        const pending = counts.waiting + counts.attention;
        const summary = `运行中 ${counts.running} · 待处理 ${pending}`;
        const short = `任务 ${counts.running + pending}`;
        taskButton.textContent = counts.running || pending ? (innerWidth < 850 ? short : summary) : "后台任务";
        taskButton.setAttribute("aria-label", `后台任务 · ${summary}`);
        taskButton.title = `后台任务 · ${summary} · 暂停 ${counts.paused}`;
    }
    showActivity(status);
    window.addEventListener("workbench-activity", event => showActivity(event.detail));
    const session=await request("/desktop/api/workspace-session");
    const tabs=new Map(session.tabs.map(t=>[String(t.id),t]));
    const main=document.querySelector("main"), nav=document.querySelector("nav"), menu=document.querySelector("select"), drawer=document.querySelector("dialog");
    const frames=new Map();
    let active, last="library", pending=Promise.resolve(),timer;
    async function pollActivity() {
        if (!document.hidden && active !== "library" && library) {
            const data = await request("/desktop/api/status?view=activity").catch(()=>null);
            if (active !== "library" && (!data || data.library === library)) showActivity(data);
        }
        setTimeout(pollActivity, 4000);
    }
    setTimeout(pollActivity, 4000);
    window.addEventListener("workbench-session", async () => {
        showActivity(await request("/desktop/api/status?view=activity").catch(()=>null));
    });
    function save(){
        clearTimeout(timer);
        if(!library)return;
        const body={library,active:last,tabs:[...tabs.values()].map(({id,mode,version,latest})=>({id,mode,version,latest}))};
        pending=pending.then(()=>request("/desktop/api/workspace-session","PUT",body)).catch(report);
    }
    window.recordMode=(id,mode,version,latest)=>{
        if(tabs.has(id)){Object.assign(tabs.get(id),{mode,version,latest});clearTimeout(timer);timer=setTimeout(save,150)}
    };
    function paint(){
        nav.replaceChildren();menu.replaceChildren(new Option("▾",""));menu.hidden=!tabs.size;
        for(const [key,t] of tabs){
            const tab=node("div","",{"data-id":key});
            const name=t.title||"论文 "+key;
            tab.append(button(name,()=>go(key),{title:name}),button("×",()=>close(key),{"aria-label":"关闭 "+name}));
            tab.onauxclick=e=>{if(e.button===1)close(key)};
            nav.append(tab);menu.add(new Option(name,key));
        }
        document.querySelectorAll("[data-id]").forEach(el=>{
            el.classList.toggle("current",el.dataset.id===active);
            if(el.dataset.id===active)el.setAttribute("aria-current","page");
            else el.removeAttribute("aria-current");
        });
        nav.querySelector(".current")?.scrollIntoView({block:"nearest",inline:"nearest"});
    }
    function close(key){
        const f=frames.get(key);
        if(f?.contentWindow.unsavedTex?.()&&!confirm("关闭论文并放弃面板内未保存的修改？"))return;
        f?.contentWindow.dispatchEvent(new Event("deactivate"));f?.remove();frames.delete(key);tabs.delete(key);
        if(last===key)last="library";
        if(active===key)go("library");else{paint();save()}
    }
    function mount(key,url,host=main){
        const f=node("iframe","",{src:url,title:key});
        frames.set(key,f);host.append(f);
        f.onload=()=>{
            if(tabs.has(key)){
                const title=f.contentDocument.querySelector("#reader-title");
                if(!title)return;
                const update=()=>{if(title.textContent&&tabs.has(key)){tabs.get(key).title=title.textContent;paint()}};
                new MutationObserver(update).observe(title,{childList:true});update();
            }
            if(key==="exports"&&active==="exports"&&!frames.has("receipt")){
                const first=f.contentDocument.querySelector('a[href^="/exports/"]');
                if(first)navigate(first.href);
            }
        };
        return f;
    }
    function go(key,url){
        if(!library && key!=="settings")key="library";
        const target=tabs.has(key)?"/desktop/papers/"+key:key==="library"?"/desktop":"/desktop/"+key;
        if(location.pathname!==target&&!returning)history.pushState(null,"",target);
        if(drawer.open)drawer.close();
        if(active!==key)frames.get(active)?.contentWindow.dispatchEvent(new Event("deactivate"));
        active=key;
        if(key==="library"||tabs.has(key))last=key;
        for(const [k,f] of frames)if(f.parentNode===main)f.hidden=k!==key&&!(key==="exports"&&k==="receipt");
        const t=tabs.get(key);
        const path=t?"/desktop/papers/"+key+"?read="+t.mode+"&version="+t.version+"&latest="+(t.latest||""):key==="library"?"/desktop":key==="exports"?"/exports":"/desktop/"+key;
        const f=frames.get(key)||mount(key,url||path);
        if(key==="exports"&&frames.has("receipt"))frames.get("receipt").contentWindow.dispatchEvent(new Event("resume-export"));
        if(t || key==="tasks" || key==="library")f.contentWindow.dispatchEvent(new Event("activate"));
        main.classList.toggle("split",key==="exports"&&frames.has("receipt"));
        if(url&&t){
            const q=new URL(url,location.origin).searchParams,d=f.contentDocument;
            if(q.get("read")==="zh")f.contentWindow.viewTranslation?.();
            else if(q.has("read"))d.getElementById("read-original")?.click();

            if(q.has("page"))f.contentWindow.locate?.(Number(q.get("page")),[]);
            if(q.has("panel"))f.contentWindow.openPanel?.(q.get("panel"));
        }
        paint();save();
    }
    window.researchFilter=async criteria=>{
        go("library");
        const frame=frames.get("library");
        for(let i=0;i<60&&!frame.contentWindow.filterResearch;i++)await new Promise(r=>setTimeout(r,100));
        await frame.contentWindow.filterResearch(criteria);
    };
    window.openResearchCandidates=async()=>{
        go("research");
        const frame=frames.get("research");
        for(let i=0;i<60&&!frame.contentWindow.openResearchCandidates;i++)await new Promise(r=>setTimeout(r,100));
        await frame.contentWindow.openResearchCandidates();
    };
    window.refreshLibrary=()=>frames.get("library")?.contentWindow.refreshLibrary?.().catch(report);
    window.invalidateResearch=()=>{
        const frame=frames.get("research");
        // A selected local file cannot be restored from sessionStorage.
        if(frame?.contentWindow.unsavedOrg?.())return;
        frame?.remove();
        frames.delete("research");
    };
    window.invalidateExports=()=>{for(const k of ["exports","receipt"]){frames.get(k)?.remove();frames.delete(k)}};
    drawer.querySelector("button").onclick=()=>drawer.close();
    drawer.onclose=()=>{
        const f=drawer.querySelector("iframe:not([hidden])");
        if(f?.getAttribute("src").includes("#organization")&&!f.contentWindow.unsavedOrg?.()){
            frames.delete(f.title);f.remove();
        }
        refreshLibrary();
    };
    window.locateOriginal=(id,page,places)=>{
        const key=String(id);
        const reader=frames.get(key)?.contentWindow;
        if(reader?.locate){
            go(key);
            reader.locate(page,places);
        }else{
            window.pendingLocation={id,page,places};
            navigate("/desktop/papers/"+key+"?page="+page);
        }
    };
    window.navigate=raw=>{
        const u=new URL(raw,location.origin),p=u.pathname;
        if(u.origin!==location.origin)return false;
        const paper=p.match(/^\/(?:desktop\/)?papers\/(\d+)$/);
        if(p==="/categories"){go("research")}else if(p==="/import"||(paper&&u.hash==="#organization")){
            for(const frame of drawer.querySelectorAll("iframe"))frame.hidden=true;
            const key=p+u.search+u.hash;
            (frames.get(key)||mount(key,key,drawer)).hidden=false;
            if(!drawer.open)drawer.showModal();
        }else if(paper&&u.searchParams.get("focus")==="tex"){
            go("tasks");
            const target=frames.get("tasks")?.contentWindow;
            if(target?.openTranslation)target.openTranslation(Number(paper[1]));
            else window.pendingTranslation=Number(paper[1]);
        }else if(paper){
            const key=paper[1];
            if(!tabs.has(key))tabs.set(key,{id:Number(key),mode:"original"});
            go(key,"/desktop/papers/"+key+u.search);
        }else if(/^\/exports\/\d+$/.test(p)){
            frames.get("receipt")?.remove();mount("receipt",p);go("exports");
        }else if(["/desktop","/papers","/desktop/tasks","/desktop/research","/desktop/settings","/exports","/desktop/exports"].includes(p)){
            go(["/desktop","/papers"].includes(p)?"library":p.split("/").pop());
        }else return false;
        return true;
    };
    window.shortcut=e=>{
        if(!e.ctrlKey||e.isComposing)return;
        const keys=["library",...tabs.keys()];
        if(e.key==="Tab"){e.preventDefault();go(keys[(keys.indexOf(active)+(e.shiftKey?-1:1)+keys.length)%keys.length])}
        if(e.key.toLowerCase()==="w"){e.preventDefault();if(tabs.has(active))close(active)}
    };
    window.prepareSwitch=async()=>{
        if([...frames.values()].some(f=>f.contentWindow.unsavedTex?.()||f.contentWindow.unsavedOrg?.())&&!confirm("切换文献库将放弃未保存的编辑，继续吗？"))return false;
        frames.get(active)?.contentWindow.dispatchEvent(new Event("deactivate"));
        save();await pending;
        await Promise.all([...frames.values()].map(f=>f.contentWindow.positionWrites));
        return true;
    };
    window.workbenchClose=async()=>{
        if([...frames.values()].some(f=>f.contentWindow.unsavedTex?.()||f.contentWindow.unsavedOrg?.())&&!confirm("退出将放弃未保存的编辑，继续吗？"))return;
        frames.get(active)?.contentWindow.dispatchEvent(new Event("deactivate"));save();await pending;await Promise.all([...frames.values()].map(f=>f.contentWindow.positionWrites));
        const s=await request("/desktop/api/status?view=activity").catch(()=>null);
        if(s?.exit_blocked !== false) {
            const message = s?.task_counts
                ? `运行中 ${s.task_counts.running} 项，排队 ${s.task_counts.waiting} 项。退出会中断后台工作。已发出的模型请求可能仍会计费，请先核对未知费用。确定退出？`
                : "未能确认任务状态，仍要退出吗？";
            if(!confirm(message))return;
        }
        window.pywebview?.api.close();
    };
    document.querySelectorAll("header>button").forEach(b=>{b.disabled=!library&&["tasks","exports","research"].includes(b.dataset.id);b.onclick=()=>go(b.dataset.id)});
    menu.onchange=()=>{if(menu.value)go(menu.value)};
    let returning=true;
    window.onpopstate=()=>{returning=true;navigate(location.href);returning=false};
    if(location.pathname==="/desktop")go(tabs.has(session.active)?session.active:"library");
    else navigate(location.href);
    returning=false;
}
