import {node,button,request} from "./desktop-common.js";

const categories={style:"表达",term:"术语",logic:"逻辑",causality:"因果",number:"数字",formula:"公式",citation:"引用",omission:"遗漏",conclusion:"结论",other:"其他"};
const states={queued:"整合全文",reserved:"待发送",waiting:"已发送 1/1 · 等待响应",checking:"正在校验",pending:"等待人工确认",compiling:"正在生成 PDF",done:"已生成",failed:"失败",interrupted:"已中断",cancelled:"已取消"};
function difference(a,b){
    const p=node("p");
    let i=0,j=0;
    while(i<a.length&&a[i]===b[i])i++;
    while(j<Math.min(a.length,b.length)-i&&a.at(-j-1)===b.at(-j-1))j++;
    p.append(a.slice(0,i),node("mark",a.slice(i,a.length-j)),a.slice(a.length-j));
    return p;
}

export function reviewPanel(panel,url,action,locate){
    let sequence=0,selected,filters={},first=true;
    const content=panel.querySelector("div");
    return async function load(task){
        const n=++sequence;
        try{
            const data=await request(url+"/final"+(selected?"?op="+selected:""));
            if(n!==sequence||!panel.isConnected)return;
            const {rows,runs,insight}=data;
            const run=runs.find(r=>r.op===selected)||runs[0];
            while(run && rows.length<data.total){
                const next=await request(url+"/final?op="+run.op+"&offset="+rows.length);
                if(n!==sequence)return;
                if(!next.rows.length || next.runs.find(r=>r.op===run.op)?.revision!==run.revision)throw new Error("结果已更新，请刷新。");
                rows.push(...next.rows);
            }
            const scroll=content.querySelector('.whole-list')?.scrollTop||0;
            content.replaceChildren();
            if((first&&run)||task.error?.code==="FINAL_PENDING")panel.open=true;
            first=false;
            if(insight){
                const details=node("details"),editor=node("textarea","",{rows:10});
                editor.value=JSON.stringify(JSON.parse(insight.material),null,2);
                details.append(node("summary","论文理解 · 术语与原文依据 · 修订 "+insight.revision),editor,
                    button("保存理解材料",()=>action("insight",{tex:editor.value,revision:insight.revision})));
                content.append(details);
            }
            if(!run){content.append(node("p","尚未终审。完整初译可在阅读器提交全文终审。"));return}
            const pick=node("select","",{"aria-label":"终审历史"});
            for(const r of runs)pick.add(new Option("终审 #"+r.op+" · "+states[r.state],r.op));
            pick.value=run.op;
            pick.onchange=()=>{selected=Number(pick.value);filters={};load(task)};
            const bar=node("div","",{class:"actions"});
            bar.append(pick);
            const fields={operation_id:run.op,revision:run.revision};
            if(run.draft)bar.append(button("切换初译版",()=>action("switch",{version:run.draft})));
            if(run.final)bar.append(button("切换终审版",()=>action("switch",{version:run.final})));
            const pending=rows.filter(r=>!r.decision).length;
            if(run.state==="pending"&&!pending)bar.append(button("仅编译终审版",()=>action("assemble",fields),{class:"primary"}));
            if(run.received&&run.failure!=="TASK_CHANGED"&&["failed","interrupted"].includes(run.state))bar.append(button("离线重新校验",()=>action("recheck",fields)));
            content.append(bar);
            const receipt=task.requests.find(r=>r.operation_id===run.op);
            const fee=receipt?.source==="api"&&[receipt.price_input,receipt.price_output,receipt.input_tokens,receipt.output_tokens].every(x=>x!=null)?
                ((receipt.price_input*receipt.input_tokens+receipt.price_output*receipt.output_tokens)/1e6).toFixed(5)+" 元":"费用未知";
            content.append(node("p",states[run.state]+(run.state==="waiting"?" · 已等待 "+Math.max(0,Math.floor(Date.now()/1000-run.started))+" 秒":"")+
                " · 输入 "+(receipt?.input_tokens??"—")+" / 输出 "+(receipt?.output_tokens??"—")+" token · "+fee+
                (run.failure?" · "+run.failure+"，初译保留，不自动重发":"")));
            if(!rows.length)return;
            const count=f=>rows.filter(f).length;
            content.append(node("strong","覆盖 "+rows.length+" · 当前人工保护 "+count(r=>r.locked)+" · 无需修改 "+count(r=>r.status==="approved"&&!r.fault)+
                " · 建议修订 "+count(r=>r.candidate)+" · 已采纳 "+count(r=>r.decision&&r.decision!=="keep")+
                " · 存疑 "+count(r=>r.status==="uncertain")+" · 校验失败 "+count(r=>r.fault)+" · 待确认 "+pending));
            content.append(node("p","术语问题 "+count(r=>r.category==="term"||r.fault==="term")+" · "+
                Object.keys(categories).filter(k=>k!=="term"&&rows.some(r=>r.category===k)).map(k=>categories[k]+" "+count(r=>r.category===k)).join(" · ")));
            const controls=node("div","",{class:"actions"}),list=node("section","",{class:"whole-list"});
            const draw=()=>{
                list.replaceChildren();
                for(const r of rows.filter(r=>Object.entries(filters).every(([k,v])=>!v||String(r[k])===v))){
                    const box=node("article"),buttons=node("div","",{class:"actions"});
                    const id=r.item, proposed=(r.decision==="manual"&&r.manual)||r.candidate||r.initial;
                    const grid=node("div","",{class:"whole-grid"});
                    for(const [label,text] of [["英文原文",node("p",r.source)],["中文初译",difference(r.initial,proposed)],[r.decision==="manual"?"人工校订":r.decision==="keep"&&r.candidate?"未采纳的建议":"终审候选",difference(proposed,r.initial)]]){
                        const col=node("div");col.append(node("small",label),text);grid.append(col)
                    }
                    box.append(node("strong","#"+r.ordinal+(r.chapter?" · 第 "+r.chapter+" 章 · ":" · 篇首 · ")+(categories[r.category]||"保留")+
                        (r.risk==="high"?" · 人工复核":"")+" · "+({keep:"保留原译",accept:"接受修改",manual:"人工校订",auto:"自动采纳"}[r.decision]||"待确认")),
                        grid,node("p",(r.reason||"")+(r.fault?" · 本地复核 "+({term:"术语不一致",marker:"保护标记异常",content:"内容风险"}[r.fault]||r.fault):"")));
                    buttons.append(locate(task.items.find(i=>i.id===id),r.page));
                    if(run.state==="pending"){
                        const decide=(decision,tex)=>action("decide",{...fields,ids:[id],decision,tex});
                        if(!r.locked&&r.candidate&&!r.fault)buttons.append(button("接受修改",()=>decide("accept"),{class:"primary"}));
                        buttons.append(button("保留原译",()=>decide("keep")),button("人工校订",()=>{
                            const editor=node("textarea","",{rows:4});editor.value=r.manual||proposed;
                            buttons.replaceChildren(editor,button("保存校订",()=>decide("manual",editor.value)),button("取消",draw));
                        }));
                    }
                    box.append(buttons);list.append(box)
                }
            };
            for(const [key,label] of Object.entries({chapter:"章节",page:"页码",category:"类型",risk:"风险",status:"结果"})){
                const select=node("select","",{"aria-label":label});
                select.add(new Option("全部"+label,""));
                for(const value of new Set(rows.map(r=>r[key]).filter(x=>x!=null)))
                    select.add(new Option(categories[value]||({high:"高风险",low:"低风险",corrected:"修订",approved:"通过",uncertain:"存疑"}[value])||label+" "+value,value));
                if(!Array.from(select.options).some(o=>o.value===filters[key]))delete filters[key];
                select.value=filters[key]||"";
                select.onchange=()=>{filters[key]=select.value;draw()};
                controls.append(select)
            }
            content.append(controls,list);draw();list.scrollTop=scroll;
        }catch(e){content.textContent=e.message}
    };
}
