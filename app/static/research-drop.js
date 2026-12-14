import {$,button,node,notice} from "./desktop-common.js";

const MIME="application/x-workbench-research-drag";

export function manualDrop(send, currentTree, selection, scheduleRefresh){
    let dragging;

    function choose(domain){
        const {nodes,path,enabled}=currentTree();
        const dialog=node("dialog",null,{"aria-label":"选择归属主题"});
        const select=node("select",null,{"aria-label":"领域下的归属主题"});
        select.add(new Option("选择一级或二级主题",""));
        for(const target of nodes){
            if([1,2].includes(target.level)&&enabled(target)&&path(target)[0].id===domain.id)
                select.add(new Option(path(target).map(x=>x.name).join(" › "),target.id));
        }
        dialog.append(node("h2",domain.name),select,button("使用所选主题",()=>{if(select.value)dialog.close("choose")}),
            button("取消",()=>dialog.close()));
        document.body.append(dialog);
        return new Promise(resolve=>{
            dialog.onclose=()=>{
                const selected=dialog.returnValue==="choose"?nodes.find(target=>target.id===select.value):null;
                dialog.remove();resolve(selected);
            };
            dialog.showModal();
        });
    }

    async function report(reply, undo=false){
        notice((undo?"已撤销 ":"已处理 ")+reply.applied.length+" 篇 · 跳过 "+reply.skipped.length+" 篇"+
            reply.skipped.map(item=>" · #"+item.paper+" "+item.reason).join(""),!!reply.skipped.length);
        if(!undo&&reply.applied.length){
            $("notice").append(" ",button("撤销本次归属调整",async event=>{
                event.stopPropagation();
                try{await report(await send({action:"review",decision:"undo",batch:reply.batch}),true)}
                catch(error){notice(error.message,true)}
            }));
        }
        await scheduleRefresh();
    }

    async function assign(target,replace,papers,revisions){
        const {enabled}=currentTree();
        if(!enabled(target))throw Error("该主题已停用。");
        if(!papers.length)throw Error("请先在文献列表勾选论文。");
        if(target.level===0)target=await choose(target);
        if(!target)return;
        const plan=await send({action:"drop-preview",topic:target.id,papers,replace,revisions});
        const counts=plan.counts;
        const summary=`设为核心 ${counts.core||0} · 增加关联 ${counts.related||0} · 替换核心 ${counts.replace||0} · 已有归属 ${counts.duplicate||0} · 受保护 ${counts.locked||0}`;
        if(!plan.id){
            notice(summary+plan.skipped.map(item=>" · #"+item.paper+" "+item.reason).join(""),!!counts.locked);
            return;
        }
        if(papers.length>1&&!confirm(`${target.name}\n${summary}\n替换后原核心保留为关联。确认提交这份冻结清单？`))return;
        await report(await send({action:"review-submit",plan:plan.id}));
    }

    return {
        start(event,id){
            const {papers,revisions}=selection(id);
            if(!papers.length||!event.dataTransfer){event.preventDefault();return}
            dragging={token:crypto.randomUUID(),papers,revisions,replace:event.shiftKey};
            event.dataTransfer.setData(MIME,dragging.token);
            event.dataTransfer.effectAllowed="copy";
        },
        end(){dragging=null},
        over(event){
            if(dragging&&event.dataTransfer.types.includes(MIME)){
                event.preventDefault();event.dataTransfer.dropEffect="copy";
            }
        },
        async drop(event,target){
            if(!dragging||event.dataTransfer.getData(MIME)!==dragging.token)return;
            event.preventDefault();
            const {papers,revisions,replace}=dragging;
            dragging=null;
            await assign(target,replace||event.shiftKey,papers,revisions);
        },
        async fromSelection(target,replace){
            const {papers,revisions}=selection();
            await assign(target,replace,papers,revisions);
        }
    };
}
