import {api,node,button,request,notice} from "./desktop-common.js";
const url=api+"/research/insights";
export async function show(panel,data,previewDraft){
    const r=await request(url);
    if(r.version!==data.version)throw Error("体系已变化，请刷新");
    const post=cmd=>request(url,"POST",{session:data.session,version:data.version,...cmd});
    const action=(name,fn)=>button(name,async()=>{try{await fn()}catch(e){notice(e.message,true)}});
    const change=(name,cmd)=>action(name,async()=>{await post(cmd);await show(panel,data,previewDraft)});
    const go=(text,f)=>action(text,()=>parent.researchFilter(f));
    const map=new Map(data.nodes.map(n=>[n.id,n]));
    const label=k=>map.get(k).parent?label(map.get(k).parent)+" › "+map.get(k).name:map.get(k).name;
    const {totals:t,cells,cross,pending,cleared,rejected,recent}=r.overview;
    panel.replaceChildren(node("h3","本库研究概览 · 按论文去重，排除归档和待核版本"),
        node("span",`人工 ${t.confirmed||0}　自动 ${t.auto||0}　历史分类 ${t.history||0}　无归属 ${t.none||0}　`),
        go("待确认 "+pending,{mode:"pending"}),go("明确未分类 "+cleared,{mode:"cleared"}),
        go("已拒绝 "+rejected,{mode:"rejected"}),go("近 30 日新增 "+recent,{mode:"recent"}));
    const section=(name,open=false)=>{
        const box=node("details");box.open=open;box.append(node("summary",name));panel.append(box);return box;
    };
    const years=section("年度分布 · 点击数值查看论文",true);
    const groups=new Map();
    for(const c of cells.sort((a,b)=>b.year-a.year)){
        if(!groups.has(c.topic)){
            const row=node("div",label(c.topic)+"　",{class:"review-row"});
            groups.set(c.topic,row);years.append(row);
        }
        groups.get(c.topic).append(go((c.year??"年份未知")+" · "+(c.status==="auto"?"自动":"人工")+" "+c.count,
            {topics:[c.topic],auto:c.status==="auto",...(c.year==null?{unknown:true}:{from:c.year,to:c.year})}));
    }
    const pairs=section("交叉主题 · "+cross.length);
    for(const c of cross.sort((a,b)=>b.count-a.count))pairs.append(go(c.topics.map(label).join(" × ")+" · "+c.count,{topics:c.topics,all:true}));
    const examples=section("人工案例 · "+r.cases.length);
    examples.append(node("p","仅使用当前体系下仍有效的本库案例。正式归属由使用人确认。"));
    for(const e of r.cases){
        const row=node("div",e.title+" · "+e.created+(!e.eligible?" · 已失效":""),{class:"review-row"});
        const cmd={action:"case",paper:e.paper,rev:e.rev};
        const toggle=change(e.enabled?"停用":"启用",{...cmd,op:e.enabled?"disable":"enable"});
        toggle.disabled=!e.eligible;
        row.append(toggle,change("移出案例",{...cmd,op:"delete"}));examples.append(row);
    }
    const words=section("未分类论文的共同关键词 · "+r.potential.length);
    function draft(word){
        const branch=n=>n.parent?[...branch(map.get(n.parent)),n]:[n];
        const parents=data.nodes.filter(n=>n.level<3&&branch(n).every(item=>item.active));
        const dialog=node("dialog",null,{"aria-label":"共同关键词草稿"});
        const target=node("select",null,{"aria-label":"选择现有父级"});
        target.add(new Option("选择现有父级",""));
        for(const item of parents)target.add(new Option(label(item.id),item.id));
        const name=node("input",null,{"aria-label":"拟新增名称",maxlength:120});name.value=word;
        const preview=node("p",null,{"aria-live":"polite"});
        const confirmDraft=action("预览所选草稿",async()=>{
            const path=[...branch(map.get(target.value)).map(item=>item.name),name.value.trim()];
            dialog.close();
            await previewDraft(path);
        });
        const update=()=>{
            confirmDraft.disabled=!target.value||!name.value.trim();
            preview.textContent=target.value?`${label(target.value)} › ${name.value.trim()} · ${["一级主题","二级主题","细分词"][map.get(target.value).level]}`:"";
        };
        target.onchange=name.oninput=update;
        update();
        dialog.append(node("h3","共同关键词草稿"),target,name,preview,confirmDraft,button("取消",()=>dialog.close()));
        dialog.onclose=()=>dialog.remove();document.body.append(dialog);dialog.showModal();
    }
    for(const p of r.potential){
        words.append(go(p.word+" · "+p.papers.length,{ids:p.papers}),change("忽略本组",{action:"ignore",signature:p.signature}),
            action("填入草稿",()=>draft(p.word)));
    }
    const history=section("体系更新与恢复 · "+(r.reminder.due?(r.reminder.overdue?"已到期 ":"下次提醒 ")+r.reminder.due:"未设置提醒"));
    for(const [months,name] of [[1,"每月"],[3,"每季度"],[6,"每半年"],[12,"每年"],[0,"关闭提醒"]]){
        const control=change(name,{action:"reminder",months});
        control.setAttribute("aria-pressed",String(months===r.reminder.months));history.append(control);
    }
    if(r.reminder.overdue){
        for(const [operation,title] of [["later","七天后提醒"],["done","完成本次整理"],["ignore","跳过本期"]])
            history.append(change(title,{action:"reminder",operation,due:r.reminder.due}));
    }
    const preview=node("div");
    for(const v of r.versions.slice(1))history.append(action("对比 v"+v.id+" · "+v.created,async()=>{
        const cmd={action:"diff",target:v.id},diff=await post(cmd),selected=new Map();
        preview.replaceChildren(node("p","仅恢复勾选项；保留后来新增的主题和论文归属。依次显示历史值、首次变化值和当前值。"));
        for(const d of diff.rows){
            const row=node("div",null,{class:"review-row"});
            row.append(node("p",label(d.id)+(d.created?" · 后续新增，保留":" · 影响 "+d.impact.papers.length+" 篇")));
            for(const field of d.fields||[]){
                const box=node("label"),check=node("input",null,{type:"checkbox"});
                const name={name:"名称",active:"启停",parent:"父级",position:"手动顺序"}[field.field]||field.field.slice(6);
                check.disabled=!!field.error;
                check.onchange=()=>{
                    const fields=selected.get(d.id)||new Set();
                    if(check.checked)fields.add(field.field);else fields.delete(field.field);
                    if(fields.size)selected.set(d.id,fields);else selected.delete(d.id);
                };
                const values=[field.old,field.base,field.now].map(value=>field.field==="parent"&&map.has(value)?label(value):value);
                box.append(check,document.createTextNode(" "+name+" · "+JSON.stringify(values)+(field.error?" · "+field.error:"")));
                row.append(box);
            }
            preview.append(row);
        }
        preview.append(action("发布选中的历史值为新版本",async()=>{
            if(!selected.size||!confirm("确认发布所选变化？"))return;
            await post({...cmd,action:"restore",digest:diff.digest,
                selected:[...selected].map(([id,fields])=>({id,fields:[...fields]}))});location.reload();
        }));
    }));
    history.append(preview);
}
