import {$,api,node,button,request} from "./desktop-common.js";

const endpoint=api+"/research/reference";

export async function show(panel,data){
    const send=cmd=>request(endpoint,"POST",{session:data.session,...cmd});
    const field=(title,el)=>{const label=node("label",title+" ");label.append(el);return label};
    const choice=(title,items)=>{
        const select=node("select",null,{"aria-label":title});
        for(const [value,text] of items)select.add(new Option(text,value));
        return select;
    };
    const topic=node("input",null,{placeholder:"输入可公开的领域词",maxlength:200,"aria-label":"公开领域词"});
    const publicApproval=node("input",null,{type:"checkbox"});
    const source=choice("来源",[["crossref","Crossref"],["openalex","OpenAlex"]]);
    const language=choice("语言",[["zh-en","中英文"],["zh","中文"],["en","英文"]]);
    const period=choice("时间范围",[["5","最近 5 年"],["1","最近 1 年"],["3","最近 3 年"],["10","最近 10 年"],["all","不限"],["custom","自定义"]]);
    const start=node("input",null,{type:"number",min:1000,"aria-label":"起始年份"});
    const end=node("input",null,{type:"number",min:1000,"aria-label":"截止年份"});
    const custom=node("div",null,{hidden:""});
    custom.append(field("起始年份",start),field("截止年份",end));
    const page=node("input",null,{type:"number",min:1,max:10,value:1,"aria-label":"检索页"});
    const ceiling=node("input",null,{type:"number",min:1,placeholder:"模型单次最高微单位","aria-label":"模型单次最高微单位"});
    const status=node("p",null,{role:"status"}),searchPreview=node("div",null,{"aria-label":"检索预览"});
    const modelPreview=node("div",null,{"aria-label":"模型预览"}),pages=node("div"),drafts=node("div"),editing=node("div");
    const selected=new Set();
    let searchRevision=0,modelRevision=0;

    function action(title,fn){
        return button(title,async(event)=>{
            event.currentTarget.disabled=true;
            try{status.textContent="";await fn()}
            catch(error){status.textContent=error.message}
            finally{event.target.disabled=false}
        });
    }
    function invalidateSearch(){searchRevision++;searchPreview.replaceChildren()}
    function invalidateModel(){modelRevision++;modelPreview.replaceChildren()}
    topic.oninput=()=>{publicApproval.checked=false;invalidateSearch()};
    publicApproval.onchange=source.onchange=language.onchange=page.oninput=start.oninput=end.oninput=invalidateSearch;
    period.onchange=()=>{custom.hidden=period.value!=="custom";invalidateSearch()};
    ceiling.oninput=invalidateModel;

    async function previewSearch(retry=false){
        const turn=++searchRevision;
        searchPreview.replaceChildren();
        const result=await send({action:"search-preview",public:publicApproval.checked,topic:topic.value,source:source.value,
            language:language.value,period:period.value,start:Number(start.value),end:Number(end.value),page:Number(page.value),retry});
        if(turn!==searchRevision)return;
        const quoted=result.scope, years=quoted.start?`${quoted.start}–${quoted.end}`:"不限";
        searchPreview.append(node("p",`${quoted.source} · ${years} · 第 ${quoted.page} 页 · 最多 ${quoted.limit} 条 · ${result.requests} 个检索请求`),
            node("p",result.url,{class:"muted"}));
        if(result.message)searchPreview.append(node("p",result.message));
        if(result.cached)searchPreview.append(node("p","使用本地检索记录"));
        if(result.retry_available&&result.cached)searchPreview.append(action("预览本页重试",()=>previewSearch(true)));
        if(result.token)searchPreview.append(action("仅确认这一次检索",async()=>{
            if(turn!==searchRevision)return;
            const current=await send({action:"search",token:result.token});
            if(turn!==searchRevision)return;
            invalidateSearch();render(current);
        }));
    }

    async function previewModel(){
        const turn=++modelRevision;
        modelPreview.replaceChildren();
        const quote=await send({action:"model-preview",pages:[...selected],ceiling:Number(ceiling.value)});
        if(turn!==modelRevision)return;
        if(quote.reused){status.textContent="已复用参考体系草稿";render(await request(endpoint));return}
        modelPreview.append(node("p",`${quote.model} · ${quote.rate.maximum} ${quote.rate.currency} 微单位 · ${quote.requests} 个模型请求`),
            node("pre",JSON.stringify(quote.fields,null,2)),action("确认生成参考草稿",async()=>{
                if(turn!==modelRevision)return;
                const saved=await send({action:"model",token:quote.token});
                if(turn!==modelRevision)return;
                invalidateModel();await refreshDraft(saved.draft);
            }));
    }

    function editor(draft=null){
        const name=node("input",null,{"aria-label":"草稿名称",maxlength:200});
        name.value=draft?.topic||topic.value.trim();
        const rows=node("textarea",null,{"aria-label":"草稿路径",rows:8,placeholder:"领域 / 一级主题 / 二级主题"});
        rows.value=(draft?.rows||[]).map(row=>row.path.join(" / ")+(row.definition?"\t"+row.definition:"" )).join("\n");
        editing.replaceChildren(node("h3",draft?"编辑参考草稿":"新建空白草稿"),field("草稿名称",name),
            node("p","每行一个路径，名称用两侧有空格的 / 分隔。定义可放在制表符后。父级单独占一行。"),rows,
            action("保存草稿",async()=>{
                const content=rows.value.split("\n").map(line=>line.trim()).filter(Boolean).map(line=>{
                    const [path,...definition]=line.split("\t");
                    return {path:path.split(" / ").map(part=>part.trim()),definition:definition.join(" ").trim()};
                });
                const saved=await send({action:"draft-save",id:draft?.id,rev:draft?.rev,topic:name.value,rows:content});
                await refreshDraft(saved.draft);
            }));
        name.focus();
    }

    function draftCard(draft){
        const item=node("details",null,{class:"review-row","data-reference-draft":draft.id});
        const checks=draft.rows.map(row=>{
            const check=node("input",null,{type:"checkbox"});
            item.append(field(row.path.join(" › ")+(row.definition?" · "+row.definition:""),check));
            return check;
        });
        item.prepend(node("summary",draft.topic+" · "+draft.rows.length+" 项"));
        item.append(action("编辑草稿",()=>editor(draft)),action("导出草稿 JSON",async()=>{
            const data=await request(endpoint+"/"+draft.id+"/export");
            const blob=URL.createObjectURL(new Blob([JSON.stringify(data,null,2)],{type:"application/json"}));
            const link=node("a",null,{href:blob,download:"参考体系草稿-"+draft.id+".json"});
            link.click();setTimeout(()=>URL.revokeObjectURL(blob),1000);
        }),action("预览所选发布项",async()=>{
            const chosen=draft.rows.filter((_,index)=>checks[index].checked);
            const paths=new Set(chosen.map(row=>JSON.stringify(row.path)));
            if(!chosen.length)throw Error("请选择要预览的路径。");
            if(chosen.some(row=>row.path.length>1&&!paths.has(JSON.stringify(row.path.slice(0,-1)))))
                throw Error("请同时选择所需父级，再进入发布预览。");
            const outline=$("rs-outline");
            if(outline.value.trim()&&!confirm("用所选参考草稿替换当前未发布的导入内容？"))return;
            $("rs-format").value="json";
            outline.value=JSON.stringify({schema:1,rows:chosen.map(row=>({path:row.path,attrs:row.definition?{"定义":row.definition}:{}}))});
            outline.dispatchEvent(new Event("input"));
            $("rs-preview").click();$("rs-preview").focus();
        }));
        return item;
    }

    function render(result){
        const valid=new Set(result.pages.filter(page=>page.status==="succeeded"&&page.count).map(page=>page.id));
        for(const id of selected)if(!valid.has(id))selected.delete(id);
        pages.replaceChildren(node("h3","检索页记录"));
        for(const batch of result.pages){
            const pick=node("input",null,{type:"checkbox"});
            pick.checked=selected.has(batch.id);pick.disabled=!valid.has(batch.id);
            pick.onchange=()=>{invalidateModel();if(pick.checked)selected.add(batch.id);else selected.delete(batch.id)};
            const plan=batch.scope, years=plan.start?`${plan.start}–${plan.end}`:"不限";
            const line=node("div",null,{class:"review-row"});
            line.append(field(`${plan.topic} · ${plan.source} · ${batch.day} · ${years} · ${plan.language} · 第 ${plan.page} 页 · ${batch.count} 条`,pick));
            if(batch.error)line.append(node("p",batch.error));
            if(batch.retry_after)line.append(node("p","最早重试时间 "+new Date(batch.retry_after*1000).toLocaleString()));
            pages.append(line);
        }
        drafts.replaceChildren(node("h3","参考草稿"),action("新建空白草稿",()=>editor()));
        for(const draft of result.drafts)drafts.append(draftCard(draft));
    }

    async function refreshDraft(id){
        render(await request(endpoint));
        const draft=drafts.querySelector(`[data-reference-draft="${id}"]`);
        if(draft)draft.open=true;
        editing.replaceChildren();
    }

    const historical=node("details");
    historical.append(node("summary","历史证据与卡片 (只读)"),action("加载旧记录",async()=>{
        const history=await request(api+"/research/discovery");
        historical.querySelectorAll(".reference-history").forEach(element=>element.remove());
        for(const item of history.cards)historical.append(node("p",item.name+" · "+(item.definition||item.status),{class:"reference-history"}));
        for(const item of history.results)historical.append(node("p",[item.source,item.day,item.status].join(" · "),{class:"reference-history"}));
        for(const item of history.records)historical.append(node("p",[item.title,item.year,item.doi,item.verified].filter(Boolean).join(" · "),{class:"reference-history"}));
    }));
    const search=node("div",null,{class:"actions"});
    search.append(topic,field("确认该词可公开",publicApproval),source,language,period,field("页码",page),
        action("预览检索范围",previewSearch),action("查看缓存",async()=>render(await request(endpoint))));
    const model=node("div",null,{class:"actions"});
    model.append(ceiling,action("预览模型输入",previewModel));
    panel.replaceChildren(node("h2","参考体系推荐"),search,custom,status,searchPreview,pages,model,modelPreview,drafts,editing,historical);
    render(await request(endpoint));
}
