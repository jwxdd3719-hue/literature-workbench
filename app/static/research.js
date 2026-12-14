import {$,api,node,button,request,notice,readState,storeState,effortLabel} from "./desktop-common.js";
import {manualDrop} from "./research-drop.js";
import {nodeDrafts} from "./research-drafts.js";
const url=api+"/research";
const fields={method:"研究方法",theory:"理论基础",object:"研究对象",paper_type:"论文类型"};
let data, byId, byParent, current, layout, timer;
const children=k=>{
    const siblings=byParent.get(k)||[];
    if(layout?.treeSort==="name")return [...siblings].sort((a,b)=>a.name.localeCompare(b.name,"zh-CN"));
    if(layout?.treeSort==="count")return [...siblings].sort((a,b)=>(data.counts[b.id]||0)-(data.counts[a.id]||0));
    if(!siblings.some(item=>item.id in data.order))return siblings;
    return [...siblings].sort((a,b)=>(data.order[a.id]??Number.MAX_SAFE_INTEGER)-(data.order[b.id]??Number.MAX_SAFE_INTEGER));
};
const path=n=>n.parent?[...path(byId.get(n.parent)),n]:[n];
const label=n=>path(n).map(x=>x.name).join(" › ");
const enabled=n=>path(n).every(x=>x.active);
const safe=fn=>async(...args)=>{try{await fn(...args)}catch(e){notice(e.message,true)}};
const send=cmd=>request(url,"POST",{version:data.version,session:data.session,...cmd});
window.addEventListener("workbench-session", ({detail}) => {
    if (data?.session !== detail.previous) return;
    data.session = detail.current;
    for(const dialog of document.querySelectorAll("dialog.rs-analysis[open]"))dialog.close();
    if (!window.refreshLibrary) safe(load)();
});
async function load(includeCounts=true){
    const result=await request(includeCounts?url:url+"?include_counts=false");
    if(data && result.session!==data.session)throw Error("库已切换，请刷新");
    if(!includeCounts&&data)result.counts=data.counts;
    data=result;
    byId=new Map(data.nodes.map(n=>[n.id,n]));
    byParent=new Map();
    for(const item of data.nodes){
        if(!byParent.has(item.parent))byParent.set(item.parent,[]);
        byParent.get(item.parent).push(item);
    }
    layout??=data.layout;
}
function select(items,placeholder){
    const el=node("select",null,{"aria-label":placeholder});
    el.add(new Option(placeholder,""));
    items.forEach(n=>el.add(new Option(label(n),n.id)));
    return el;
}
function tree(box,action,chosen=[],search="",options={}){
    box.replaceChildren();
    function branch(parent,host){
        for(const n of children(parent)){
            if(n.level>2)continue;
            const text=n.name+(enabled(n)?"":" · 停用");
            const b=button(text,event=>action(n,event),{title:label(n),"aria-pressed":chosen.includes(n.id)});
            if(box.id==="rs-tree")b.dataset.node=n.id;
            if(box.id==="subjects"){
                b.dataset.topic=n.id;
                b.append(node("small",data.counts[n.id]||0,{"data-count-topic":n.id}));
            }
            if(options.drop){
                b.ondragover=options.drop.over;
                b.ondrop=safe(event=>options.drop.drop(event,n));
            }
            if(options.nodeDrag){
                b.draggable=enabled(n);
                b.ondragstart=event=>options.nodeDrag.start(event,n);
                b.ondragend=options.nodeDrag.end;
                b.ondragover=options.nodeDrag.over;
                b.ondrop=safe(event=>options.nodeDrag.drop(event,n));
            }
            if(options.menu){
                b.oncontextmenu=event=>{event.preventDefault();options.menu(n,b)};
                b.onkeydown=event=>{if(event.key==="ContextMenu"||event.shiftKey&&event.key==="F10"){
                    event.preventDefault();options.menu(n,b);
                }};
            }
            b.addEventListener("keydown",event=>{
                const {key}=event;
                if(!["ArrowUp","ArrowDown","ArrowLeft","ArrowRight","Home","End"].includes(key))return;
                const ownFolder=b.parentElement.tagName==="SUMMARY"?b.closest("details"):null;
                if(key==="ArrowRight"&&ownFolder&&!ownFolder.open){
                    event.preventDefault();ownFolder.open=true;return;
                }
                if(key==="ArrowLeft"){
                    event.preventDefault();
                    if(ownFolder?.open)ownFolder.open=false;
                    else (ownFolder?ownFolder.parentElement:b.parentElement)?.closest("details")
                        ?.querySelector(":scope > summary button")?.focus();
                    return;
                }
                if(key==="ArrowRight"&&!ownFolder)return;
                const visible=[...box.querySelectorAll("button")].filter(control=>control.getClientRects().length);
                const index=key==="Home"?0:key==="End"?visible.length-1:visible.indexOf(b)+(key==="ArrowUp"?-1:1);
                event.preventDefault();visible[index]?.focus();
            });
            if(n.level===2){
                if(!search||label(n).toLowerCase().includes(search))host.append(b);
                continue;
            }
            const folder=node("details"), summary=node("summary");
            folder.open=!!search || !(layout.closed||[]).includes(n.id);
            summary.append(b);folder.append(summary);
            branch(n.id,folder);
            if(!search||folder.children.length>1||label(n).toLowerCase().includes(search))host.append(folder);
            folder.ontoggle=()=>{
                if(search||box.id!=="subjects"||!folder.isConnected)return;
                const closed=new Set(layout.closed||[]);
                if(folder.open)closed.delete(n.id);else closed.add(n.id);
                saveLayout({closed:[...closed]});
            };
        }
    }
    branch(null,box);
    if(!box.children.length)box.append(node("p",search?"没有匹配主题":box.id==="rs-tree"?"暂无领域，可新建或导入体系。":"请在研究管理中建立领域",{class:"muted"}));
}

function topicMenu(n,anchor,commands){
    const dialog=node("dialog",null,{"aria-label":"主题操作"});
    dialog.append(node("h3",label(n)));
    for(const [title,operation] of commands)dialog.append(button(title,safe(async()=>{
        dialog.close();await operation();
    })));
    dialog.append(button("关闭",()=>dialog.close()));
    dialog.onclose=()=>{dialog.remove();if(anchor.isConnected)anchor.focus()};
    document.body.append(dialog);dialog.showModal();
}

function termPicker(group,available,save,create){
    const dialog=node("dialog",null,{class:"rs-analysis","aria-label":"添加细分词"});
    const query=node("input",null,{"aria-label":"搜索现有细分词",placeholder:"搜索已有细分词"});
    const list=node("div"),picked=new Set();
    const name=node("input",null,{"aria-label":"新细分词名称",placeholder:"新细分词名称",maxlength:80});
    const feedback=node("p",null,{role:"status"});
    function draw(){
        list.replaceChildren();
        const keyword=query.value.trim().toLowerCase();
        for(const item of available){
            if(!(`${item.name} ${item.attrs["别名"]||""}`).toLowerCase().includes(keyword))continue;
            const label=node("label"),check=node("input",null,{type:"checkbox"});check.checked=picked.has(item.id);
            check.onchange=()=>{if(check.checked)picked.add(item.id);else picked.delete(item.id)};
            label.append(check," "+item.name);list.append(label);
        }
        if(!list.children.length)list.append(node("p","没有匹配词"));
    }
    function run(fn){
        return async()=>{try{await fn();dialog.close()}catch(error){feedback.textContent=error.message}};
    }
    const apply=run(async()=>{if(!picked.size)throw Error("请选择细分词。");await save([...picked])});
    query.oninput=draw;
    query.onkeydown=event=>{if(event.key==="Enter"&&picked.size){event.preventDefault();apply()}};
    dialog.append(node("h2",group.path.at(-1)),query,list,button("添加所选细分词",apply),name,
        button("创建并添加细分词",async()=>{
            if(!name.value.trim()||!confirm("确认创建并添加「"+name.value.trim()+"」？"))return;
            await run(()=>create(name.value.trim()))();
        }),feedback,button("取消",()=>dialog.close()));
    dialog.onclose=()=>dialog.remove();
    draw();document.body.append(dialog);dialog.showModal();query.focus();
}

async function moveOrder(node,direction,beforeNode){
    const siblings=byParent.get(node.parent)||[];
    const before=[...siblings].sort((a,b)=>(data.order[a.id]??Number.MAX_SAFE_INTEGER)-(data.order[b.id]??Number.MAX_SAFE_INTEGER)).map(x=>x.id);
    const old=before.indexOf(node.id),order=[...before];
    const next=beforeNode?before.indexOf(beforeNode):direction===0?0:Math.min(order.length-1,Math.max(0,old+direction));
    if(next===old)return;
    order.splice(old,1);order.splice(next,0,node.id);
    data.order=await send({action:"reorder",anchor:node.id,before,order});
    saveLayout({treeSort:"manual"});
}

async function topicPaperIds(n){
    const result=await send({action:"scope-preview",scope:{kind:"filter",filters:{research:{topics:[n.id]}}}});
    return result.papers;
}

function topicCommands(n,render){
    const move=dir=>async()=>{await moveOrder(n,dir);render()};
    return [["分析当前主题",async()=>analyze(await topicPaperIds(n),true)],
        ["建议下级或细分词",async()=>analyze(await topicPaperIds(n),true,{propose:true})],
        ["查看相近名称",()=>{
            const match=n.norm;
            const names=data.nodes.filter(item=>item.id!==n.id&&item.level===n.level&&
                (item.norm.includes(match)||match.includes(item.norm)||String(item.attrs["别名"]||"").toLowerCase().includes(match)));
            notice(names.length?names.map(label).join(" · "):"没有符合当前名称规则的相近主题。");
        }],
        ["导出该分类文献",async()=>{
            const ids=await topicPaperIds(n);
            if(!confirm(`导出「${n.name}」中的 ${ids.length} 篇文献？`))return;
            const result=await request(api+"/exports","POST",{paper_ids:ids});
            parent.invalidateExports?.();notice("已提交导出 #"+result.export_id);
        }],
        ["固定到同级首位",move(0)],["同级上移",move(-1)],["同级下移",move(1)]];
}
function saveLayout(changes){
    Object.assign(layout,changes);
    clearTimeout(timer);
    timer=setTimeout(safe(()=>send({action:"layout",layout})),160);
}
export async function manager(){
    await load();
    const drafts=nodeDrafts(data.session);
    const audit=safe(async()=>{
        $("rs-review").hidden=false;
        await reviewPanel();
    });
    $("rs-audit").onclick=audit;
    $("rs-scope").onclick=()=>analyze([],false,{kind:"unclassified"});
    $("rs-billing").onclick=safe(openBilling);
    const candidatePanel=node("section",null,{"aria-label":"候选主题"});
    candidatePanel.hidden=true;
    window.openResearchCandidates=safe(async()=>{
        await showCandidates(candidatePanel);
        candidatePanel.hidden=false;
        candidatePanel.tabIndex=-1;
        candidatePanel.focus();
    });
    $("rs-audit").parentNode.append(button("候选主题",safe(async()=>{
        if(candidatePanel.hidden)await window.openResearchCandidates();
        else candidatePanel.hidden=true;
    })));
    $("rs-review").after(candidatePanel);
    $("rs-insights").onclick=safe(async()=>{
        const panel=$("rs-overview");panel.hidden=!panel.hidden;
        if(!panel.hidden)await (await import("./research-insights.js")).show(panel,data,async path=>{
            await previewInput(new Blob([JSON.stringify({schema:1,rows:[{path}]})]),"json",2);
            $("rs-rows").scrollIntoView({block:"nearest"});
            $("rs-rows").querySelector("input:not(:disabled)")?.focus();
        });
    });
    $("rs-discover").onclick=safe(async()=>{
        const panel=$("rs-evidence");
        panel.hidden=!panel.hidden;
        if(!panel.hidden)await (await import("./research-discovery.js")).show(panel,data);
    });
    initAutomatic();
    $("rs-local").onclick=safe(async()=>{
        if(!confirm("按本库题名、作者关键词和已启用的主题规则生成建议？不联网，不修改正式归属。"))return;
        const result=await send({action:"local"});
        notice("本地分析完成，共 "+Object.values(result).reduce((x,y)=>x+y,0)+" 篇");
        parent.refreshLibrary?.();
        await audit();
    });
    const update=safe(async (cmd,onSaved)=>{
        await send({action:"publish",...cmd});
        onSaved?.();
        parent.refreshLibrary?.();
        location.reload();
    });
    function edit(n){
        const version=data.version;
        for(const item of $("rs-tree").querySelectorAll("button[data-node]"))item.setAttribute("aria-pressed",item.dataset.node===String(n.id));
        const panel=$("rs-attrs"), name=node("input",null,{"aria-label":"主题名称"}), active=node("input",null,{type:"checkbox"});
        name.value=n.name;active.checked=n.active;
        panel.replaceChildren(node("h2",["领域","一级主题","二级主题","细分词"][n.level]),name,active," 启用");
        const attrs={...n.attrs};
        const fields=node("div",null,{class:"attr-fields"});
        panel.append(fields);
        for(const key of new Set([...(n.level?["英文名","定义","研究边界","包含词","排除词","别名","相关主题","判断规则"]:["学科","研究视角","方法","重点期刊","机构","数据库","时间范围","语言","排除方向","偏好"]),...Object.keys(attrs)])){
            const input=node("input",null,{placeholder:key,"aria-label":key});
            input.value=attrs[key]||"";
            input.oninput=()=>attrs[key]=input.value;
            const field=node("label",key);
            field.append(input);
            fields.append(field);
        }
        let child;
        panel.append(button("保存为新版本",()=>{
            if(child?.value)return notice("下级名称尚未提交，请先确认新增或清空名称。",true);
            const stamp=JSON.stringify([name.value,active.checked,attrs]);
            return update({version,changes:[{id:n.id,name:name.value,active:+active.checked,attrs}]},()=>{
                if(name.isConnected&&!child?.value&&stamp===JSON.stringify([name.value,active.checked,attrs]))drafts.remove(n.id);
            });
        },{class:"primary"}));
        if(enabled(n)){
            const operation=node("select",null,{"aria-label":"结构变更"});
            for(const [v,title] of [["retire","退役"],["move","移动到"],["merge","合并至"]]){
                if(v!=="move"||n.level)operation.add(new Option(title,v));
            }
            const area=node("div");
            operation.onchange=()=>{
                const op=operation.value;
                const target=select(data.nodes.filter(t=>t.level===n.level-(op==="move"?1:0)&&t.id!==n.id&&enabled(t)),"选择目标");
                area.replaceChildren();
                if(op!=="retire")area.append(target);
                const preview=node("div");
                target.onchange=()=>preview.replaceChildren();
                area.append(button("预览影响",safe(async()=>{
                    const query={id:n.id,target:target.value,operation:op};
                    const impact=await send({action:"impact",...query});
                    if(!preview.isConnected||target.value!==query.target||operation.value!==op)return;
                    const cmd={action:"restructure",...query,impact};
                    preview.replaceChildren(node("p","涉及 "+impact.nodes.length+" 个节点，"+impact.papers.length+" 篇论文。原路径停用，已有归属和排除保留，归属迁移需另行确认。"));
                    for(const p of impact.papers)preview.append(node("p","#"+p.id+" "+(p.title||"无题名")));
                    if(impact.conflicts.length){
                        preview.append(node("p","目标下存在同名项："+impact.conflicts.join("、"),{role:"alert"}));
                    }else preview.append(button("确认结构变更",()=>update(cmd)));
                })),preview);
            };
            operation.onchange();panel.append(node("hr"),operation,area);
        }
        if(n.level===2){
            panel.append(node("h3","下属细分词"));
            for(const term of children(n.id))panel.append(button(term.name,()=>edit(term),{class:"rs-chip"}));
        }
        if(n.level<3){
            child=node("input",null,{placeholder:["一级主题","二级主题","细分词"][n.level]});
            panel.append(child,button("确认新增",()=>{
                const value=child.value;
                return update({version,rows:[{path:[...path(n).map(x=>x.name),value]}]},()=>{
                    if(child.isConnected&&child.value===value){child.value="";child.dispatchEvent(new Event("input",{bubbles:true}))}
                });
            }));
        }
        drafts.bind(n,version,name,active,attrs,child,()=>edit(n));
    }
    $("rs-version").textContent="当前版本 v"+data.version;
    let draggedNode;
    const nodeType="application/x-workbench-research-node";
    const nodeDrag={
        start(event,n){
            if(!event.dataTransfer||!enabled(n)){event.preventDefault();return}
            draggedNode={id:n.id,token:crypto.randomUUID()};
            event.dataTransfer.setData(nodeType,draggedNode.token);event.dataTransfer.effectAllowed="move";
        },
        end(){draggedNode=null},
        over(event){
            if(draggedNode&&event.dataTransfer.types.includes(nodeType)){event.preventDefault();event.dataTransfer.dropEffect="move"}
        },
        async drop(event,target){
            if(!draggedNode||event.dataTransfer.getData(nodeType)!==draggedNode.token)return;
            event.preventDefault();
            const source=byId.get(draggedNode.id);draggedNode=null;
            if(!source||source===target)return;
            if(source.parent===target.parent){await moveOrder(source,0,target.id);renderTree();return}
            const destination=target.level===source.level-1?target:byId.get(target.parent);
            if(!destination||destination.level!==source.level-1||!enabled(destination))throw Error("没有有效的目标父级。");
            edit(source);
            const operation=$("rs-attrs").querySelector('select[aria-label="结构变更"]');
            operation.value="move";operation.onchange();
            const select=$("rs-attrs").querySelector('select[aria-label="选择目标"]');
            select.value=destination.id;
            [...$("rs-attrs").querySelectorAll("button")].find(button=>button.textContent==="预览影响").click();
        }
    };
    const managerSearch=$("rs-manager-search");
    const renderTree=()=>tree($("rs-tree"),edit,[],managerSearch.value.trim().toLowerCase(),{nodeDrag,menu:(n,anchor)=>{
        const focus=selector=>()=>{edit(n);$("rs-attrs").querySelector(selector)?.focus()};
        const change=operation=>()=>{
            edit(n);
            const select=$("rs-attrs").querySelector('select[aria-label="结构变更"]');
            if(select){select.value=operation;select.onchange();select.focus()}
        };
        const commands=[["重命名",focus('[aria-label="主题名称"]')],["编辑标准",focus('#rs-attrs input[placeholder]')]];
        if(n.level<3){
            const title=["一级主题","二级主题","细分词"][n.level];
            commands.push(["新增"+title,focus(`[placeholder="${title}"]`)]);
        }
        commands.push(...topicCommands(n,renderTree));
        if(enabled(n)){
            if(n.level)commands.push(["移动到另一父级",change("move")]);
            commands.push(["合并主题",change("merge")],["停用并预览引用",change("retire")]);
        }
        topicMenu(n,anchor,commands);
    }});
    managerSearch.oninput=renderTree;
    renderTree();
    if(data.nodes.length)edit(byId.get(drafts.selected)||children(null)[0]||data.nodes[0]);
    const file=$("rs-file"),fmt=$("rs-format"),outline=$("rs-outline"),publish=$("rs-publish");
    const indent=$("rs-indent");
    let draftKey="workbench.researchDraft:"+data.session;
    const draft=readState(draftKey,{});
    if(typeof draft.text==="string")outline.value=draft.text;
    if([...fmt.options].some(option=>option.value===draft.format))fmt.value=draft.format;
    if(["2","4"].includes(draft.indent))indent.value=draft.indent;
    const saveDraft=()=>storeState(draftKey,{text:outline.value,format:fmt.value,indent:indent.value});
    $("rs-import").open=!data.nodes.length||Boolean(outline.value);
    window.unsavedOrg=()=>Boolean(outline.value.trim()||file.files.length||drafts.dirty());
    let previewRevision=0;
    const invalidate=()=>{previewRevision++;publish.hidden=true;publish.onclick=null;$("rs-rows").replaceChildren()};
    window.addEventListener("workbench-session",({detail})=>{
        draftKey="workbench.researchDraft:"+detail.current;
        saveDraft();
        invalidate();
    });
    file.onchange=()=>{if(file.files.length)fmt.value=file.files[0].name.split(".").pop().toLowerCase();invalidate()};
    outline.oninput=()=>{file.value="";saveDraft();invalidate()};
    fmt.onchange=indent.onchange=()=>{saveDraft();invalidate()};
    async function previewInput(content,format,indent){
        $("rs-import").open=true;
        invalidate();
        const turn=previewRevision;
        const body=new FormData();
        body.append("file",content);
        const {rows,token,digest,version,omitted}=await request(url+"/preview?tracked=true&fmt="+format+"&indent="+indent,"POST",body);
        if(turn!==previewRevision)return;
        if(version!==data.version)throw Error("体系已变化，请刷新后重新预览。");
        const checks=[];
        if(omitted.length){
            const missing=node("details",null,{id:"rs-omitted"});
            missing.append(node("summary","工作簿缺少 "+omitted.length+" 行，当前库保留这些节点"));
            const list=node("ul");
            for(const row of omitted)list.append(node("li",row.path.join(" › ")+" · 基准 v"+row.base));
            missing.append(list);
            $("rs-rows").append(missing);
        }
        for(const row of rows){
            const line=node("label",null,{title:JSON.stringify(row.raw)});
            const check=node("input",null,{type:"checkbox"});
            check.disabled=!!row.error;
            const prior=data.nodes.find(n=>JSON.stringify(path(n).map(x=>x.name))===JSON.stringify(row.path));
            const conflict=!row.operation && prior && (prior.active!==row.active || Object.entries(row.attrs).some(([k,v])=>prior.attrs[k]!==v));
            check.disabled ||= !!conflict;
            check.checked=!check.disabled&&!row.duplicate&&(!!row.operation||!prior);
            const description=row.path.slice(0,3).join(" › ")+(row.path[3]?"　细分词 · "+row.path[3]:"");
            line.append(check," "+row.line+"　"+(row.error||row.operation||(conflict?"属性冲突":prior||row.duplicate?"复用":"新增"))+"　"+description);
            if(row.error)line.append(node("pre",JSON.stringify(row.raw)));
            $("rs-rows").append(line);checks.push([check,row]);
            if(row.move_conflict){
                const move=row.move_conflict, refs=move.references;
                const box=node("div",null,{class:"review-row"});
                box.append(node("p",move.from.join(" › ")+" → "+move.to.join(" › ")),
                    node("p",`子树 ${move.subtree} 项 · 受影响论文 ${move.papers} 篇 · 归属 ${refs.links} · 细分词 ${refs.terms} · 排除 ${refs.exclusions} · 案例 ${refs.cases} · 历史决定 ${refs.events} · 重定向 ${refs.redirects} · 建议 ${refs.suggestions} · 有属性节点 ${move.rule_nodes}`),
                    button("在分类体系中审阅",()=>edit(byId.get(move.node))));
                $("rs-rows").append(box);
            }
        }
        publish.hidden=!rows.length;
        publish.onclick=()=>{
            const lines=checks.filter(([c])=>c.checked).map(([,r])=>r.line);
            if(lines.length&&confirm("确认发布 "+lines.length+" 行及所列父级？不改变已有论文归属。"))
                update({action:"publish-import",token,digest,lines});
        };
    }
    $("rs-preview").onclick=safe(()=>previewInput(file.files[0]||new Blob([outline.value]),fmt.value,$("rs-indent").value));
    for(const format of ["csv","json","md","txt"]){
        $(format==="json"?"rs-export":"rs-"+format).onclick=safe(async()=>{
            if(["md","txt"].includes(format)&&!confirm("大纲只保留名称和层级。定义、规则、停用状态等属性不会写入。继续导出？"))return;
            const payload=await request(url+"/export?fmt="+format);
            const text=format==="csv"?"\ufeff"+payload:format==="json"?JSON.stringify(payload,null,2):payload;
            const a=node("a",null,{download:"研究体系-v"+data.version+"."+format});
            a.href=URL.createObjectURL(new Blob([text],{type:format==="json"?"application/json":"text/plain;charset=utf-8"}));
            a.click();setTimeout(()=>URL.revokeObjectURL(a.href),3000);
        });
    }
    $("rs-preview").disabled=false;
    const legacyBox=$("rs-legacy");
    const ledger=node("section",null,{id:"rs-map-receipts","aria-label":"历史映射回执"});
    const legacyList=node("div");
    legacyBox.append(ledger,legacyList);
    let mappingBusy=false;
    async function advanceMapping(job,action){
        const perform=(action,job)=>send({action,id:job.id,cursor:job.cursor});
        job=await perform(action,job);
        while((job.phase==="apply"&&job.counts.pending)||(job.phase==="undo"&&job.counts.applied)){
            const next=await perform("map-step",job);
            if(next.cursor<=job.cursor)throw Error("批次进度未更新，请刷新回执。");
            job=next;
            ledger.firstChild.textContent=`批次 #${job.batch} 已提交分段 ${job.cursor}`;
        }
        return job;
    }
    function runMapping(fn){
        return safe(async()=>{
            if(mappingBusy)return;
            mappingBusy=true;
            try{
                const job=await fn();
                notice("已保存历史映射回执 #"+job.batch);
                parent.refreshLibrary?.();
            }finally{
                mappingBusy=false;
                await Promise.all([showMappings(),showLegacy()]);
            }
        });
    }
    async function showMappings(){
        const jobs=await request(url+"/mapping-batches");
        ledger.replaceChildren(node("h3","历史映射回执"));
        const names={pending:"待映射",applied:"已映射",conflict:"跳过",failed:"映射失败",cancelled:"已取消",reversed:"已撤销",kept:"保留后来修改","undo-failed":"撤销失败"};
        for(const job of jobs){
            const details=node("details",null,{"data-map-batch":job.batch});
            details.open=job===jobs[0];
            const outcomes=Object.entries(job.counts).map(([key,count])=>names[key]+" "+count);
            details.append(node("summary",`批次 #${job.batch} · ${job.total} 篇 · ${outcomes.join(" · ")}`));
            for(const item of job.exceptions)details.append(node("p","#"+item.paper+" · "+item.reason));
            const current=job.scheme===data.version||job.phase==="undo";
            if(current&&(job.counts.pending||job.phase==="undo"&&job.counts.applied))
                details.append(button("继续剩余分段",runMapping(()=>advanceMapping(job,"map-step"))));
            if(current&&(job.counts.failed||job.counts["undo-failed"]))
                details.append(button("重试失败项",runMapping(()=>advanceMapping(job,"map-retry"))));
            if(job.phase==="apply"&&(job.counts.applied||job.counts.pending||job.counts.failed))
                details.append(button("撤销整个映射批次",runMapping(async()=>{
                    if(!confirm("撤销批次 #"+job.batch+"？已被编辑的论文会保留。"))return job;
                    return advanceMapping(job,"map-undo");
                })));
            ledger.append(details);
        }
    }
    await showMappings();
    async function showLegacy(){
        const legacy=await request(url+"/legacy");
        legacyList.replaceChildren();
        if(!legacy.length)legacyList.append(node("p","暂无待映射论文"));
        const categories=new Set();
        const destination=select(data.nodes.filter(n=>!n.level&&enabled(n)),"选择继承领域");
        const impact=node("div");
        const invalidateInheritance=()=>impact.replaceChildren();
        destination.onchange=invalidateInheritance;
        if(legacy.length)legacyList.append(destination,button("预览批量继承",safe(async()=>{
            if(!destination.value||!categories.size)return;
            const cmd={domain:destination.value,categories:[...categories]};
            const snapshot=JSON.stringify(cmd);
            const result=await send({action:"inherit-preview",...cmd});
            if(snapshot!==JSON.stringify({domain:destination.value,categories:[...categories]}))return;
            impact.replaceChildren(...result.rows.map(r=>node("p",r.name+" · "+r.status+(r.active?"":" · 停用"))));
            if(result.rows.every(r=>r.status!=="启停冲突"))
                impact.append(button("确认建立一级主题",()=>update({action:"inherit",...cmd,digest:result.digest})));
        })),impact);
        for(const key of new Set(legacy.map(r=>r.category_id))){
            const papers=legacy.filter(r=>r.category_id===key);
            const old=papers[0];
            const checked=node("input",null,{type:"checkbox","aria-label":"继承 "+old.name});
            checked.onchange=()=>{
                if(checked.checked)categories.add(key);else categories.delete(key);
                invalidateInheritance();
            };
            const entry=node("div");
            entry.append(checked,button(old.name+" · "+papers.length+(old.active?"":" · 停用"),()=>{
                const panel=$("rs-attrs");
                const target=select(data.nodes.filter(n=>[1,2].includes(n.level)&&enabled(n)),"选择映射目标");
                panel.replaceChildren(node("h2",old.name),node("p","以下操作只迁移勾选的论文。旧值保留在历史中。"),target);
                const selected=new Map(), table=node("div"), count=node("p",null,{role:"status"});
                let page=0;
                const mark=p=>selected.set(p.id,{id:p.id,rev:p.rev});
                const recount=()=>count.textContent="已选择 "+selected.size+" 篇";
                function draw(){
                    table.replaceChildren();
                    for(const p of papers.slice(page*50,(page+1)*50)){
                        const row=node("label"),check=node("input",null,{type:"checkbox","data-map-paper":p.id});
                        check.checked=selected.has(p.id);
                        check.onchange=()=>{if(check.checked)mark(p);else selected.delete(p.id);recount()};
                        row.append(check," "+(p.category_source==="user"&&p.category_confirmed?"人工":p.category_source==="ai"?"旧 AI":"待核实")+" · "+(p.title||"#"+p.id));
                        table.append(row,node("br"));
                    }
                    if(page)table.append(button("上一页",()=>{page--;draw()}));
                    if((page+1)*50<papers.length)table.append(button("下一页",()=>{page++;draw()}));
                    recount();
                }
                panel.append(button("选择本分类全部",()=>{papers.forEach(mark);draw()}),
                    button("清空选择",()=>{selected.clear();draw()}),count,table,
                    button("确认所选归属",runMapping(async()=>{
                        if(!target.value||!selected.size)throw Error("请选择映射目标和论文。");
                        if(selected.size>5000)throw Error("每批最多选择 5000 篇，可按页分批选择。");
                        if(!confirm("将 "+selected.size+" 篇论文的核心主题设为 "+label(byId.get(target.value))+"？"))
                            return {batch:"未提交"};
                        const job=await send({action:"map-start",category:key,papers:[...selected.values()],topic:target.value,token:crypto.randomUUID()});
                        selected.clear();draw();
                        return advanceMapping(job,"map-step");
                    })));
                draw();
            }));
            legacyList.append(entry);
        }
    }
    await showLegacy();

}

export async function setupResearch(apply,toggle,get,selection){
    await load(false);
    const workspace=$("library-workspace"),rail=$("rs-rail"),handle=$("rs-resize");
    const narrow=()=>innerWidth<980;
    const width=w=>{
        workspace.style.setProperty("--detail-width",Math.min(Math.max(w,285),Math.max(285,innerWidth*.4))+"px");
    };
    let small,compact;
    const resize=()=>{
        width(layout.width||342);
        if(compact!==(innerWidth<=740))toggle("collections",innerWidth>740);
        if(small!==narrow())toggle("detail",!narrow()&&!layout.hidden);
        small=narrow();compact=innerWidth<=740;
    };
    resize();
    window.addEventListener("resize",resize);
    handle.onpointerdown=e=>handle.setPointerCapture(e.pointerId);
    handle.onpointermove=e=>{if(handle.hasPointerCapture(e.pointerId)&&!narrow())width(innerWidth-e.clientX)};
    handle.onpointerup=()=>{if(!narrow())saveLayout({width:$("workspace-detail").offsetWidth})};
    handle.ondblclick=()=>{width(342);saveLayout({width:342})};
    handle.onkeydown=e=>{
        if(["ArrowRight","ArrowLeft"].includes(e.key)){
            width($("workspace-detail").offsetWidth+(e.key==="ArrowLeft"?12:-12));handle.onpointerup();
        }
    };
    let focus;
    document.querySelectorAll(".rs-part").forEach((section,i)=>{
        if(i!==2 && layout["part"+i]!=null)section.open=layout["part"+i];
        section.ontoggle=()=>{if(i!==2)saveLayout({["part"+i]:section.open})};
        const title=section.firstChild.textContent;
        const b=button(["ⓘ","◇","✧","≡","#","▤","✎","↗"][i],()=>{
            section.open=true;section.firstChild.focus();section.scrollIntoView({block:"nearest"});focus=b;
        },{title,"aria-label":title});
        rail.append(b);
    });
    document.addEventListener("keydown",e=>{
        if(e.key==="Escape"&&!document.querySelector("dialog[open]")){
            if(narrow()){if(innerWidth<=740)toggle("collections",false);toggle("detail",false);$("toggle-detail").focus()}
            else focus?.focus();
        }
    });
    let renderedFilter;
    const drops=manualDrop(send,()=>({nodes:data.nodes,path,enabled}),selection,()=>window.refreshLibrary());
    const filterKey=()=>{
        const {topics,...controls}=get().research||{};
        return JSON.stringify([get().category,controls]);
    };
    function render(){
        renderedFilter=filterKey();
        const f=get().research||{},topics=f.topics||[];
        $("category").value=get().category;
        tree($("subjects"),safe(async(n,event)=>{
            const filter=get().research||{}, selected=filter.topics||[];
            const next=event.ctrlKey?(selected.includes(n.id)?selected.filter(k=>k!==n.id):[...selected,n.id]):
                selected.length===1&&selected[0]===n.id?[]:[n.id];
            await apply({category:get().category==="uncategorized"?"":get().category,research:{...filter,mode:"",topics:next}});
        }),topics,$("rs-search").value.trim().toLowerCase(),{drop:drops,menu:(n,anchor)=>topicMenu(n,anchor,[
            ["调整所选论文归属",()=>drops.fromSelection(n,false)],
            ["把所选论文设为核心",()=>drops.fromSelection(n,true)],
            ...topicCommands(n,render),["打开研究管理",()=>parent.navigate('/desktop/research')]])});
        const panel=$("rs-filters");
        panel.replaceChildren();
        const sort=node("select",null,{"aria-label":"主题顺序"});
        for(const [value,name] of [["manual","手动顺序"],["name","按名称"],["count","按篇数"]])sort.add(new Option(name,value));
        sort.value=layout.treeSort||"manual";
        sort.onchange=()=>{saveLayout({treeSort:sort.value});render()};
        panel.append(sort);
        const term=select(data.nodes.filter(n=>n.level===3).map(n=>({...n,name:"细分词 · "+n.name})),"不限细分词");
        for(const opt of [...term.options].slice(1)){
            const t=byId.get(opt.value);
            opt.text=t.name+"（"+label(byId.get(t.parent))+"）";
        }
        term.value=f.terms?.[0]||"";
        panel.append(term);
        const inputs={};
        for(const [key,title] of Object.entries({...fields,from:"起始年份",to:"结束年份"})){
            const el=node("input",null,{placeholder:title,"aria-label":title});
            el.value=f.facets?.[key]?.join("、")||f[key]||"";
            panel.append(el);inputs[key]=el;
        }
        const all=node("input",null,{type:"checkbox"});all.checked=f.all;
        panel.append(all," 同时命中",button("应用",safe(async()=>{
            const facets={};
            for(const k of Object.keys(fields))if(inputs[k].value.trim())facets[k]=inputs[k].value.split("、");
            await apply({research:{topics:get().research?.topics||[],all:all.checked,terms:term.value?[term.value]:[],
                facets,from:inputs.from.value,to:inputs.to.value}});
        })));
    }
    $("rs-search").oninput=render;
    for(const [id,category,mode] of [["empty","uncategorized",""],["pending","","pending"],["reset","",""]]){
        $("rs-"+id).onclick=safe(()=>apply({category,research:{mode}}));
    }
    $("rs-open-candidates").onclick=safe(()=>parent.openResearchCandidates());
    render();
    return {drag:drops,label:id=>byId.has(id)?label(byId.get(id)):String(id),counts:c=>{
        if(!c)return;
        const previous=data.counts;
        data.counts=c;
        if(renderedFilter!==filterKey()||layout.treeSort==="count"&&
            (Object.keys(previous).length!==Object.keys(c).length||Object.keys(c).some(key=>previous[key]!==c[key]))){
            render();
            return;
        }
        const selected=new Set(get().research?.topics||[]);
        for(const control of $("subjects").querySelectorAll("button[data-topic]")){
            const key=control.dataset.topic,pressed=String(selected.has(key)),count=String(c[key]||0);
            if(control.getAttribute("aria-pressed")!==pressed)control.setAttribute("aria-pressed",pressed);
            if(control.lastElementChild.textContent!==count)control.lastElementChild.textContent=count;
        }
    },refresh:async()=>{await load(false);current=null;render()},remember:visible=>{if(!narrow())saveLayout({hidden:!visible})}};
}

let assignmentPicker;
function assignmentTopics(links){
    if(assignmentPicker?.nodes!==data.nodes){
        const control=select(data.nodes.filter(n=>[1,2].includes(n.level)&&enabled(n)),"选择研究主题");
        assignmentPicker={nodes:data.nodes,control,
            options:new Map([...control.options].slice(1).map(option=>[option.value,option])),excluded:new Set()};
    }
    const {control,options,excluded}=assignmentPicker;
    const linked=new Set(links.map(link=>link.topic));
    for(const key of excluded){
        if(!linked.has(key))options.get(key).hidden=options.get(key).disabled=false;
    }
    for(const key of linked){
        if(options.has(key))options.get(key).hidden=options.get(key).disabled=true;
    }
    assignmentPicker.excluded=new Set([...linked].filter(key=>options.has(key)));
    control.value="";
    return control;
}

export function researchDetail(paper){
    const info=paper.research;
    if(!info||!data)return;
    const stamp=[paper.id,info.rev,data.version,...paper.suggestions.map(x=>x.id)].join("/");
    if(stamp===current)return;
    current=stamp;
    const box=$("rs-links"),panel=$("rs-facets"),links=info.links;
    const commit=safe(async(next,extra={})=>{
        if(current!==stamp)throw Error("论文已切换");
        if(!extra.facetsOnly&&info.mode==="legacy"&&!confirm("确认替换原主分类「"+paper.category?.name+"」？原值保留在历史中。"))return;
        await send({action:"assign",paper:paper.id,rev:info.rev,links:next,...extra});
        await window.refreshLibrary();
    });
    box.replaceChildren();panel.replaceChildren();
    document.querySelectorAll(".rs-part")[2].open=false;
    const proposals=$("rs-proposals");
    proposals.parentNode.firstChild.textContent="AI 建议 "+paper.suggestions.filter(x=>x.origin==="model").length+" · 本地 "+paper.suggestions.filter(x=>x.origin==="local").length+" · 案例 "+paper.suggestions.filter(x=>x.origin==="case").length;
    proposals.replaceChildren();
    for(const s of paper.suggestions){
        if(!s.links.every(l=>byId.has(l.topic)))continue;
        const entry=reviewRow(s);
        const proposed=s.recheck&&s.links.find(link=>link.role==="core");
        if(proposed){
            const original=links.find(link=>link.role==="core");
            entry.append(button("审阅建议核心",safe(async()=>{
                if(current!==stamp)throw Error("论文已切换。");
                if(!confirm("将核心从「"+(original?.path.join(" › ")||"无")+"」换为「"+
                    label(byId.get(proposed.topic))+"」？原核心保留为关联，其他归属保留。"))return;
                const next=links.map(link=>({...link,role:link.topic===proposed.topic?"core":"related"}));
                if(!next.some(link=>link.topic===proposed.topic))next.push({...proposed,terms:[]});
                await decide("replace-recheck",[{...s,links:next}]);
            })));
        }
        proposals.append(entry);
    }
    if(paper.suggestion_history?.length){
        const history=node("details");
        history.append(node("summary","历史模型建议（只读） · "+paper.suggestion_history.length));
        for(const item of paper.suggestion_history.filter(s=>s.links.every(link=>byId.has(link.topic)))){
            history.append(node("p",description(item)));
        }
        proposals.append(history);
    }
    if(info.mode==="manual")proposals.append(button("只读重评",()=>analyze([paper.id],true)));
    if(["historic","open"].includes(info.mode)){
        proposals.append(button("分析选项",()=>analyze([paper.id])));
        const supplement=node("details"),fields={};
        supplement.append(node("summary","补充分析题录"));
        for(const [key,title] of Object.entries({title:"题名",author_keywords:"作者关键词（用、分隔）",abstract:"作者摘要"})){
            const input=node(key==="abstract"?"textarea":"input",null,{placeholder:title,"aria-label":title});
            input.value=key==="author_keywords"?(info.metadata[key]||[]).join("、"):info.metadata[key]||"";
            fields[key]=input;supplement.append(input);
        }
        supplement.append(button("仅保存补充内容",safe(async()=>{
            if(current!==stamp)throw Error("已切换论文");
            await send({action:"metadata",paper:paper.id,rev:info.rev,fields:Object.fromEntries(
                Object.entries(fields).filter(([,e])=>e.value.trim()).map(([k,e])=>[k,e.value.trim()]))});
            await window.refreshLibrary();
        })));
        proposals.append(supplement);
        proposals.append(button("本地分析",safe(async()=>{
            const result=await send({action:"local",papers:[paper.id]});
            if(!result.pending&&!result.reused&&!result.insufficient&&!result.conflict)notice(Object.keys(result).join(" "));
            await window.refreshLibrary();
        })));
    }
    if(!links.length)box.append(node("p",info.mode==="legacy"?"原主分类 · "+paper.category.name+"（待映射）":
        info.mode==="cleared"?"保持未分类":info.mode==="hold"?"历史状态待核实":"未分类"));
    for(const item of links){
        const group=node("div",null,{class:"rs-group"});
        group.append(node("strong",(item.role==="core"?"核心":"关联")+" · "+item.path[0]),node("div",item.path.slice(1).join(" › ")+(item.inactive?" · 已停用，待映射":"")));
        function change(terms){
            return commit(links.map(x=>x===item?{...x,terms}:x),{restore:terms});
        }
        item.terms.forEach((k,i)=>group.append(button(item.labels[i]+" ×",()=>change(item.terms.filter(t=>t!==k)),{class:"rs-chip",title:"移除 "+item.labels[i]})));
        if(byId.get(item.topic)?.level===2&&enabled(byId.get(item.topic))){
            const available=children(item.topic).filter(n=>enabled(n)&&!item.terms.includes(n.id));
            group.append(button("＋ 细分词",()=>termPicker(item,available,keys=>change([...item.terms,...keys]),async name=>{
                if(current!==stamp)throw Error("论文已切换。");
                await send({action:"term-create",paper:paper.id,rev:info.rev,topic:item.topic,name});
                await window.refreshLibrary();
            })));
        }
        if(item.role!=="core")group.append(button("设为核心",()=>commit(links.map(x=>({...x,role:x===item?"core":"related"})))));
        group.append(button("移除归属",()=>{if(confirm("同时移除该归属下的细分词？"))commit(links.filter(x=>x!==item))}));
        box.append(group);
    }
    if(info.automatic)box.append(node("strong","自动归类 · 请人工核查"));
    if(info.mode==="manual"&&!info.automatic&&links.some(link=>link.role==="core"))box.append(button("核实并设为案例",safe(async()=>{
        if(current!==stamp)return;
        await request(url+"/insights","POST",{session:data.session,version:data.version,action:"case",op:"add",paper:paper.id,rev:info.rev});
        notice("案例仅用于本库匹配");
    })));
    const pick=assignmentTopics(links);
    box.append(pick);
    for(const [role,title] of [["core","设为核心"],["related","＋ 关联"]]){
        box.append(button(title,()=>{
            if(!pick.value)return;
            if(role==="core"&&links.some(l=>l.role==="core")&&!confirm("将原核心保留为关联主题？"))return;
            commit([...links.map(x=>role==="core"?{...x,role:"related"}:x),{topic:pick.value,role,terms:[]}],{restore:[pick.value]});
        }));
    }
    box.append(info.mode==="cleared"?button("解除保护",()=>commit([],{release:true})):button("保持未分类",()=>{
        if(!links.length||confirm("清空全部 "+links.length+" 个归属和 "+links.flatMap(x=>x.terms).length+" 个细分词并保护？"))commit([]);
    }));
    const inputs={};
    for(const [k,title] of Object.entries(fields)){
        const el=node("input",null,{placeholder:"多个值用、分隔"});
        el.value=(info.facets[k]||[]).join("、");
        const row=node("label",title);row.append(el);panel.append(row);inputs[k]=el;
    }
    panel.append(button("保存结构化标签",()=>commit(links,{facets:Object.fromEntries(Object.entries(inputs).map(([k,v])=>[k,v.value.split("、")])),facetsOnly:true})));
}

function description(row){
    const links=row.links.map(l=>label(byId.get(l.topic))+(l.terms.length?"　细分词 · "+l.terms.map(t=>byId.get(t).name).join("、"):""));
    const alternatives=(row.alternatives||[]).map(id=>byId.get(id)).filter(Boolean).map(label);
    const status={ambiguous:"有歧义",no_fit:"无合适主题",insufficient:"资料不足"}[row.classification];
    return [(row.origin==="local"?"本地规则":row.origin==="case"?"人工案例":"模型建议"),
        row.recheck?"只读重评":null,status,...links,...alternatives].filter(Boolean).join(" · ");
}

async function showCandidates(panel){
    const {groups,version}=await request(url+"/candidates");
    if(version!==data.version)throw Error("主题体系已更新，请刷新。");
    panel.replaceChildren(node("h2","候选主题 · "+groups.length));
    for(const item of groups){
        const section=node("details",null,{class:"review-row"}), name=node("input",null,{"aria-label":"候选名称"});
        name.value=item.name;
        const parent=select(data.nodes.filter(n=>n.level===item.level-1&&enabled(n)),"选择父级");
        if(item.parent)parent.value=item.parent;
        section.append(node("summary",item.name+" · "+(item.papers.length===1?"仅 1 篇":item.papers.length+" 篇")+
            " · "+(item.parent?label(byId.get(item.parent)):"父级待确认")),name,parent);
        for(const paper of item.papers)section.append(node("p","#"+paper.id+" · "+(paper.title||"未题名")));
        const reference={id:item.id,signature:item.signature};
        section.append(button("仅确认建立主题",safe(async()=>{
            if(!parent.value||!name.value.trim())throw Error("请选择父级并确认名称。");
            if(!confirm("在 "+label(byId.get(parent.value))+" 下建立「"+name.value.trim()+"」？论文归属需另行审核。"))return;
            const result=await send({action:"candidate-create",...reference,parent:parent.value,name:name.value});
            panel.replaceChildren(node("p","主题已建立，待单独审核 "+result.papers.length+" 篇。"),
                button("查阅候选论文",()=>parentWindowFilter(result.papers)),
                button("刷新研究管理",()=>location.reload()));
        })),button("忽略当前这一组",safe(async()=>{
            await send({action:"candidate-ignore",...reference});
            await showCandidates(panel);
        })));
        panel.append(section);
    }
}

function parentWindowFilter(ids){
    return window.parent.researchFilter({ids});
}
async function decide(decision,items,batch){
    if(!items.length&&!batch)return;
    if(decision==="undo"){
        await reviewReceipt(await send({action:"review",decision,batch}));
        return;
    }
    const preview=await send({action:"review-freeze",decision,items});
    if(!confirm("确认提交冻结清单中的 "+preview.count+" 篇？之后的筛选和翻页不会改变本批。"))return;
    await reviewReceipt(await send({action:"review-submit",plan:preview.id}));
}

async function reviewReceipt(reply){
    notice("已处理 "+reply.applied.length+"，跳过 "+reply.skipped.length+
        reply.skipped.map(x=>" #"+x.paper+" "+x.reason).join(""),!!reply.skipped.length);
    parent.refreshLibrary?.();
    if($("research").hidden===false)await reviewPanel();
}
function reviewRow(item){
    const row=node("div",null,{class:"review-row"});
    row.append(node("p",description(item)));
    if(item.status==="pending")row.append(button("采纳",safe(()=>decide("accept",[item]))));
    row.append(button("拒绝",safe(()=>decide("reject",[item]))));
    const entries=Object.entries(item.reject_targets||{});
    if(entries.length){
        const options=node("select",null,{"aria-label":"拒绝单项目标"});
        for(const [key,label] of entries)options.add(new Option(label,key));
        row.append(options,button("仅拒绝所选目标",safe(async()=>{
            await send({action:"reject-target",paper:item.paper,id:item.id,generation:item.generation,target:options.value});
            if($("research").hidden===false)await reviewPanel();
            window.refreshLibrary?.();
        })));
    }
    if(item.recheck){
        row.append(node("p","在文献详情中确认要修改的归属。"));
        return row;
    }
    const edit=select(data.nodes.filter(n=>[1,2].includes(n.level)&&enabled(n)),"改选核心主题");
    row.append(edit,button("按改选采纳",safe(()=>{
        if(edit.value)return decide("edit",[{...item,links:[{topic:edit.value,role:"core",terms:[]}]}]);
    })));
    return row;
}
async function reviewPanel(){
    const box=$("rs-review"),result=await request(url+"/suggestions");
    if(result.version!==data.version){notice("主题体系已更新，请刷新。",true);return}
    const q=node("input",null,{placeholder:"筛选论文、领域、主题"}),status=node("select");
    for(const [v,name] of [["","全部状态"],["pending","待确认"],["conflict","有歧义"],["insufficient","信息不足"]])status.add(new Option(name,v));
    const list=node("div"),chosen=new Map(),tools=node("div",null,{class:"actions"});
    box.replaceChildren(node("h2","分类审核 · "+result.items.length),tools,list);
    const marked=node("span");
    let offset=0,matches=[];
    function count(){marked.textContent="已选 "+chosen.size}
    function draw(){
        count();
        matches=result.items.filter(x=>(!status.value||x.status===status.value)&&(x.title+" "+description(x)).includes(q.value.trim()));
        list.replaceChildren();
        for(const item of matches.slice(offset,offset+50)){
            const row=reviewRow(item),check=node("input",null,{type:"checkbox"}),title=node("label");
            check.checked=chosen.has(item.id);
            check.onchange=()=>{if(check.checked)chosen.set(item.id,item);else chosen.delete(item.id);count()};
            title.append(check," "+(item.title||"#"+item.paper));row.prepend(title);list.append(row);
        }
        if(offset)list.append(button("上一页",()=>{offset-=50;draw()}));
        if(offset+50<matches.length)list.append(button("下一页",()=>{offset+=50;draw()}));
    }
    q.oninput=status.onchange=()=>{chosen.clear();offset=0;draw()};
    tools.append(q,status,button("全选本页",()=>{matches.slice(offset,offset+50).forEach(x=>chosen.set(x.id,x));draw()}),
        button("选择全部匹配",()=>{chosen.clear();matches.forEach(x=>chosen.set(x.id,x));draw()}),
        button("清空",()=>{chosen.clear();draw()}),marked);
    const edit=select(data.nodes.filter(n=>[1,2].includes(n.level)&&enabled(n)),"批量指定核心");
    for(const [kind,name] of [["accept","采纳"],["reject","拒绝"],["edit","改选"]]){
        if(kind==="edit")tools.append(edit);
        tools.append(button(name,safe(async()=>{
            let items=[...chosen.values()];
            if(!items.length||(kind==="edit"&&!edit.value))return;
            if(kind==="edit")items=items.map(x=>({...x,links:[{topic:edit.value,role:"core",terms:[]}]}));
            await decide(kind,items);
        })));
    }
    if(result.last)tools.append(button("撤销最近一批",safe(()=>{
        if(confirm("撤销批次 #"+result.last+"？已被编辑的论文会跳过。"))return decide("undo",[],result.last);
    })));
    const related=select(data.nodes.filter(n=>[1,2].includes(n.level)&&enabled(n)),"批量关联目标");
    tools.append(related);
    for(const [action,title] of [["add-related","增加关联"],["remove-related","移除关联"]]){
        tools.append(button(title,safe(async()=>{
            if(!related.value||!chosen.size)return;
            await decide(action,[...chosen.values()].map(item=>({...item,topic:related.value})));
        })));
    }
    const legacyRefused=result.refused.filter(item=>!(result.target_refusals||[]).some(target=>target.paper===item.paper));
    if(legacyRefused.length){
        const refused=node("details");
        refused.append(node("summary","本版已拒绝 · "+legacyRefused.length));
        for(const item of legacyRefused){
            const row=node("div",(item.title||"#"+item.paper)+" · "+description(item),{class:"review-row"});
            row.append(button("重新考虑",safe(async()=>{
                await send({action:"reconsider",paper:item.paper,batch:item.batch,id:item.id});
                parent.refreshLibrary?.();await reviewPanel();
            })));
            refused.append(row);
        }
        box.append(refused);
    }
    if(result.target_refusals?.length){
        const rejected=node("details",null,{"aria-label":"逐目标拒绝"});
        rejected.append(node("summary","逐目标拒绝 · "+result.target_refusals.length));
        for(const item of result.target_refusals){
            const line=node("div",(item.title||"#"+item.paper)+" · "+item.label,{class:"review-row"});
            line.append(button("仅重新考虑此项",safe(async()=>{
                await send({action:"reconsider-target",paper:item.paper,target:item.target});
                parent.refreshLibrary?.();
                await reviewPanel();
            })));
            rejected.append(line);
        }
        box.append(rejected);
    }
    if(result.plans?.length){
        const frozen=node("details",null,{"aria-label":"冻结审核清单"});
        frozen.append(node("summary","冻结审核清单 · "+result.plans.length));
        for(const plan of result.plans){
            const row=node("div",plan.count+" 篇 · 已完成 "+plan.applied,{class:"review-row"});
            row.append(button("继续此清单",safe(async()=>{
                if(confirm("继续尝试这份冻结清单？已成功项目不会再次写入。"))
                    await reviewReceipt(await send({action:"review-submit",plan:plan.id}));
            })));
            frozen.append(row);
        }
        box.append(frozen);
    }
    draw();
}

function initAutomatic(){
    const enable=$("rs-enable"),disable=$("rs-revoke"),status=$("rs-auto-status");
    const amounts=(amount,currency)=>new Intl.NumberFormat("zh-CN",{style:"currency",currency,
        maximumFractionDigits:6}).format(amount/1e6);
    let refreshing=false, activeDialog=false;
    function display(state){
        const caption={off:"已关闭",on:"已开启",paused:"已暂停"};
        enable.hidden=state.state==="on";
        enable.textContent=state.state==="paused"?"重新授权并开启":"开启自动分析";
        disable.hidden=state.state==="off";
        const expiry=state.expires?"（至 "+new Date(state.expires*1000).toLocaleString("zh-CN")+"）":"";
        status.dataset.state=state.state;
        status.textContent=[caption[state.state],state.authorization+expiry].filter(Boolean).join(" · ");
        $("rs-auto-model").textContent=["主模型 "+(state.binding?.model||"未配置"),
            state.binding && "思考强度 "+(state.plan?.reasoning?.label || effortLabel(state.binding.reasoning_effort))].filter(Boolean).join(" · ");
        const currency=state.plan?.rate.currency, limits=state.limits;
        const fees=limits?"本月已核实际费用 "+amounts(limits.actual,currency)+" · 额度占用 "+
            amounts(limits.occupied,currency)+" · 剩余额度 "+amounts(limits.remaining,currency)+" / "+limits.requests+" 次":"费用与额度待核验";
        const latest=state.latest?new Date(state.latest.replace(" ","T")+"Z").toLocaleString("zh-CN"):"暂无";
        $("rs-auto-usage").textContent=fees+" · 待分析 "+state.pending+" 篇 · 最近请求 "+latest;
        $("rs-auto-error").textContent=state.error||"";
    }
    async function refresh(){
        const state=await request(url+"/automatic");
        if(state.session!==data.session)throw Error("文献库已切换，请刷新。");
        display(state);
        return state;
    }
    const poll=async()=>{
        if(refreshing||activeDialog||document.hidden||window.frameElement?.hidden||$("research").hidden)return;
        refreshing=true;
        try{await refresh()}catch(error){$("rs-auto-error").textContent=error.message}
        finally{refreshing=false}
    };
    poll();
    const clock=setInterval(poll,2500);
    window.addEventListener("pagehide",()=>clearInterval(clock),{once:true});
    disable.onclick=safe(async()=>{
        disable.disabled=true;
        try{
            await send({action:"revoke-grant"});
            await refresh();
            notice("自动分析已关闭。已发请求仍可能计费。");
        }finally{disable.disabled=false}
    });
    enable.onclick=safe(async()=>{
        if(activeDialog)return;
        activeDialog=true;
        enable.disabled=true;
        try{
            const state=await refresh();
            if(!state.can_enable||state.state==="on"){
                $("rs-auto-error").tabIndex=-1;
                $("rs-auto-error").focus();
                return;
            }
            const {plan,limits}=state,{rate}=plan;
            const dialog=node("dialog",null,{class:"rs-analysis","aria-label":"开启自动分析"});
            const error=node("p",null,{role:"status"});
            const confirmButton=button("确认开启",async()=>{
                confirmButton.disabled=true;
                try{
                    await send({action:"enable-automatic",confirmation:state.confirmation});
                    await refresh();
                    dialog.close();
                }catch(failure){error.textContent=failure.message}
                finally{confirmButton.disabled=false}
            },{class:"primary"});
            dialog.append(node("h2","开启自动分析"),
                node("p","只分析开启后提交并符合条件的新论文。向主模型发送题名、作者摘要、作者关键词及匹配所需的候选主题名称。"),
                node("p","分析生成待审核的分类建议。正式分类归属由你确认。"),
                node("p",plan.binding.model+" · 思考强度 "+plan.reasoning.label+" · "+plan.target),
                node("p","每篇至多一次请求，按服务商账单计费。每次预留上限 "+
                    amounts(rate.maximum,rate.currency)+"。当前可用 "+
                    amounts(limits.remaining,rate.currency)+" / "+limits.requests+" 次。费用未核实时保留预留。"),
                node("p","授权最多 30 天，受费率有效期和本库及共享月度额度限制。"),
                error,confirmButton,button("取消",()=>dialog.close()));
            document.body.append(dialog);
            dialog.showModal();
            await new Promise(resolve=>{dialog.onclose=()=>{dialog.remove();resolve()}});
        }finally{enable.disabled=false;activeDialog=false}
    });
}

async function openBilling(){
    const dialog=node("dialog",null,{class:"rs-analysis","aria-label":"额度与核账"});
    const body=node("div");
    const money=node("input",null,{type:"number",min:1,"aria-label":"本库月限额微单位"});
    const count=node("input",null,{type:"number",min:1,"aria-label":"本库每月请求上限"});
    const currency=node("input",null,{maxlength:3,"aria-label":"币种"});
    const field=(control,title)=>{const label=node("label");label.append(control,title);return label};
    function show(state){
        const code=currency.value||state.tariff?.currency||state.policies[0]?.currency||"CNY";
        currency.value=code;
        const policy=state.policies.find(item=>item.currency===code);
        money.value=policy?.monthly||"";
        count.value=policy?.requests||"";
        body.replaceChildren(node("p",state.tariff?state.binding.model+" · "+state.tariff.revision+
            " · 每次预留 "+state.tariff.maximum+" "+state.tariff.currency+" 微单位 · 共享月限额 "+state.tariff.monthly:
            "尚无可验证费率，当前仅可本地分析。"));
        if(!state.ledger){
            body.append(node("p",state.message||"尚无已核验的共享账本。"));
            return;
        }
        const names={held:"发送中或待核占用",unknown:"结果未知",bounded:"有响应待核价",charged:"已核实际费用"};
        body.append(node("p","账期 "+state.ledger.month+" · 当前文献库"));
        for(const row of state.ledger.totals)
            body.append(node("p",names[row.state]+" · "+row.requests+" 次 · "+row.amount+" "+row.currency+" 微单位"));
        for(const call of state.ledger.calls){
            const line=node("div",null,{class:"review-row"});
            line.append(node("p","#"+call.id+" · "+names[call.state]+" · "+call.month+" · "+call.amount+" "+call.currency+" 微单位"));
            for (const usage of call.usage || []) {
                const measured = key => usage.source === "api" ? usage[key] ?? "暂无数据" : "暂无数据";
                line.append(node("p", [call.model, "思考强度 "+effortLabel(usage.reasoning_effort, "旧版策略"),
                    "输入 "+measured("input_tokens"), "输出 "+measured("output_tokens"),
                    "推理 "+measured("reasoning_tokens")].filter(Boolean).join(" · ")));
            }
            if(call.state!=="charged"&&call.local_instance&&["unknown","bounded"].includes(call.local_state)){
                const actual=node("input",null,{type:"number",min:0,max:call.reserved,"aria-label":"账单实际金额微单位"});
                const proof=node("input",null,{maxlength:120,"aria-label":"账单凭证编号"});
                line.append(field(actual,"实际金额（微单位）"),field(proof,"账单凭证编号"),button("确认核账",safe(async()=>{
                    if(actual.value===""||!proof.value.trim())throw Error("请填写实际金额和账单凭证编号。");
                    if(!confirm("确认已核对该条账单？核账不会再次发送论文。"))return;
                    show(await send({action:"billing-reconcile",call:call.id,amount:Number(actual.value),proof:proof.value}));
                })));
            }
            body.append(line);
        }
    }
    const tariff=node("details");
    const tariffFields=[
        ["revision","费率来源或账单版本","text"],
        ["currency","费率币种","text"],
        ["maximum","单次费用上限（微单位）","number"],
        ["monthly","共享月额度（微单位）","number"],
        ["requests","共享每月请求上限","number"],
        ["output_tokens","单次最大输出 Token","number"],
        ["valid_until","费率有效至（本地时间）","datetime-local"]
    ];
    const tariffInputs=Object.fromEntries(tariffFields.map(([key,label,type])=>[key,node("input",null,{type,"aria-label":label})]));
    let billing=await request(url+"/billing");
    for(const [key,,type] of tariffFields){
        const value=billing.tariff?.[key];
        const local=value&&type==="datetime-local"?new Date((value-new Date(value*1e3).getTimezoneOffset()*60)*1e3)
            .toISOString().slice(0,16):value;
        tariffInputs[key].value=local??({currency:"CNY",output_tokens:1024}[key]??"");
    }
    tariff.append(node("summary","主模型费率与费用保护"),
        node("p","请按服务商已核实的定价填写覆盖输入、输出和推理的单次最高费用。1 元或 1 美元等于 1,000,000 微单位。每次按上限预留，再按账单核销。"),
        ...tariffFields.map(([key,label])=>field(tariffInputs[key],label)),
        button("保存主模型费率",safe(async()=>{
            if(!billing.binding)throw Error("请先在模型设置中配置并选择主模型。");
            const fields=Object.fromEntries(tariffFields.map(([key,,type])=>[key,type==="number"?Number(tariffInputs[key].value):
                type==="datetime-local"?Math.floor(new Date(tariffInputs[key].value).getTime()/1000):tariffInputs[key].value.trim()]));
            fields.currency=fields.currency.toUpperCase();
            if(!confirm("确认所填费用上限适用于当前主模型与端点？保存费用设置不会发送请求。"))return;
            billing=await request("/desktop/api/research-tariff","PUT",{...fields,binding:billing.binding,session:data.session});
            currency.value=billing.tariff.currency;
            show(billing);
            notice("主模型费率已保存。");
        })));
    tariff.open=!billing.tariff;
    dialog.append(node("h2","额度与核账"),field(currency,"币种"),field(money,"本库月限额（微单位）"),
        field(count,"本库每月请求上限"),button("保存本库额度",safe(async()=>{
            show(await send({action:"budget-set",currency:currency.value.trim().toUpperCase(),
                monthly:Number(money.value),requests:Number(count.value)}));
        })),tariff,body,button("关闭",()=>dialog.close()));
    show(billing);
    dialog.onclose=()=>dialog.remove();
    document.body.append(dialog);dialog.showModal();
}

export function analyze(ids,existing=false,initialScope=null){
    if(!ids.length&&!initialScope)return;
    const dialog=node("dialog",null,{class:"rs-analysis"});
    const result=node("div"),cap=node("input",null,{type:"number",placeholder:"单批最高微单位",min:1});
    const abstract=node("input",null,{type:"checkbox"});
    const standards=node("input",null,{type:"checkbox"}),propose=node("input",null,{type:"checkbox"});
    propose.checked=!!initialScope?.propose;
    const recheck=node("input",null,{type:"checkbox"});
    recheck.checked=existing;
    const range=node("select",null,{"aria-label":"批次范围"});
    if(ids.length)range.add(new Option("已勾选 "+ids.length+" 篇","selected"));
    if(initialScope?.kind==="filter")range.add(new Option("全部命中（跨页）","filter"));
    const collection=initialScope?.filters?.collection_id;
    if(collection)range.add(new Option("当前收藏夹及子夹","collection"));
    for(const [value,title] of [["unclassified","全部未分类"],["domain","指定领域"],["recheck","已分类重评"]])
        range.add(new Option(title,value));
    const domain=select(data.nodes.filter(n=>!n.level&&enabled(n)),"选择领域");
    domain.hidden=true;
    const exclude=node("input",null,{placeholder:"排除的论文编号（逗号分隔）","aria-label":"排除论文编号"});
    const group=node("input",null,{type:"number",min:1,max:4,value:1,"aria-label":"每次请求最多篇数"});
    function scope(){
        const skipped=exclude.value.trim()?exclude.value.split(/[,，]/).map(x=>Number(x.trim())):[];
        return {kind:range.value,papers:range.value==="recheck"&&ids.length===0?undefined:ids,domain:domain.value,
            filters:initialScope?.filters,collection,exclude:skipped};
    }
    let revision=0;
    const local=button("使用本地规则",safe(async()=>{
        const counts=await send({action:"local",scope:scope()});
        result.textContent="已检查 "+Object.values(counts).reduce((a,b)=>a+b,0)+" 篇，请到研究管理审核。";
        await window.refreshLibrary();
    }));
    const preview=button("预览模型发送内容",async()=>{
        const turn=++revision;
        result.replaceChildren();
        try{
            const options={abstract:abstract.checked,standards:standards.checked,propose:propose.checked,
                recheck:recheck.checked||range.value==="recheck"};
            const quote=await send({action:"quote",scope:scope(),...options,group:Number(group.value),ceiling:Number(cap.value)});
            if(turn!==revision)return;
            result.append(node("p",quote.target+" · "+quote.binding.model+" · 思考强度 "+quote.reasoning.label+" · 最多 "+quote.requests+" 次，预留 "+quote.maximum+
                " 微单位 "+quote.rate.currency+" · 费率 "+quote.rate.revision+" · 冻结 "+quote.papers.length+
                " 篇 · 待处理 "+quote.items.length+" 篇 · 复用 "+quote.reuse.length+" 篇 · 跳过 "+quote.blocked.length+" 篇 · 报价有效至 "+new Date(quote.expires_at*1000).toLocaleTimeString("zh-CN")),
                node("details",null,{"aria-label":"冻结论文编号"}),
                node("pre",JSON.stringify({发送:quote.items,跳过:quote.blocked},null,2)));
            result.querySelector("details").append(node("summary","冻结论文编号"),node("p",quote.papers.join("、")));
            if(quote.requests)result.append(button("仅授权本批",safe(async()=>{
                const id=await send({action:"confirm",token:quote.token});
                result.textContent="已提交后台任务 #"+id;
            })));
        }catch(error){if(turn===revision)result.textContent=error.message}
    });
    const invalidate=()=>{revision++;result.replaceChildren()};
    abstract.onchange=standards.onchange=propose.onchange=recheck.onchange=cap.oninput=invalidate;
    range.onchange=()=>{domain.hidden=range.value!=="domain";invalidate()};
    domain.onchange=exclude.oninput=group.oninput=invalidate;
    const option=(control,text)=>{const element=node("label");element.append(control,text);return element};
    dialog.append(node("h2","主题分析"),range,domain,exclude,option(group,"每次请求最多篇数"),
        node("p","默认仅本地匹配。模型可接收题名、作者关键词和启用的候选主题名称，无全文。"),
        local,node("hr"),cap,option(abstract,"发送作者摘要"),option(standards,"发送最小分类标准"),
        option(propose,"允许提出新增主题"),option(recheck,"只读重评已分类论文"),preview,result,button("关闭",()=>dialog.close()));
    dialog.onclose=()=>dialog.remove();
    document.body.append(dialog);dialog.showModal();
}

export async function modelFilter(instruction){
    const ceiling=Number(prompt("请输入本次费用上限（微单位）。取消则不发送。"));
    if(!ceiling)return;
    const quote=await request(url+"/filter","POST",{session:data.session,instruction,ceiling});
    if(quote.reused)return quote.result;
    if(confirm("仅发送以下语句给 "+quote.target+" / "+quote.model+"，思考强度 "+quote.reasoning.label+"，最多一次，费用上界 "+quote.rate.maximum+
        " 微单位 "+quote.rate.currency+"。确认发送？\n"+instruction))
        return request(url+"/filter","POST",{token:quote.token,session:data.session});
}

export function localFilter(instruction){
    return request(url+"/filter","POST",{session:data.session,instruction,local:true});
}
