import {$,api,button,node,notice,request} from "./desktop-common.js";

const base=api+"/visual";
const names={translation:"逐页翻译",final_review:"TeX 终审"};
function field(label,el){
    const wrap=node("label",label+"　");
    wrap.append(el);
    return wrap;
}
function details(label,...children){
    const d=node("details");
    d.append(node("summary",label),...children);
    return d;
}
function guarded(fn,output){
    return async()=>{try{await fn()}catch(e){if(output)output.textContent=e.message;else notice(e.message,true)}};
}

export function capabilities(host){
    const panel=details("费率与服务限制");
    panel.className="visual";
    host.append(panel);
    async function load(){
        const profiles=await request(base+"/caps");
        panel.replaceChildren(panel.firstChild,node("p","按服务商公布的参数填写，相同连接共享设置。"));
        const labels={pdf:"单次视觉 PDF 数",image:"单次整页图片数",file_mb:"单文件 MB",body_mb:"请求 MB",pixels:"单图像素",context:"上下文 Token",output:"输出预算 Token",per_page:"每页 Token 预留",input_price:"输入 USD / 百万",output_price:"输出 USD / 百万",json_mode:"支持 JSON 模式",prefer_image:"优先图片"};
        const seen=new Set();
        for(const [role,p] of Object.entries(profiles)){
            if(seen.has(p.key))continue;
            seen.add(p.key);
            const grid=node("div","",{class:"vgrid"}),inputs={};
            const prices=node("div","",{class:"vgrid"});
            const shared=Object.keys(profiles).filter(k=>profiles[k].key===p.key).map(k=>names[k]);
            panel.append(node("h4",shared.join(" / ")+" · "+p.model),node("small",p.base+" · v"+p.version+" · "+p.spec.source),prices,details("输入格式与容量",grid));
            for(const [key,title] of Object.entries(labels)){
                const input=node("input","",{type:typeof p.spec[key]==="boolean"?"checkbox":"number",min:0,step:"any"});
                if(input.type==="checkbox")input.checked=p.spec[key];else input.value=p.spec[key]??"";
                inputs[key]=input;
                (key.endsWith("_price")?prices:grid).append(field(title,input));
            }
            panel.append(button("保存费率与限制",guarded(async()=>{
                const data={source:"人工确认 · "+new Date().toLocaleDateString()};
                for(const [k,i] of Object.entries(inputs))data[k]=i.type==="checkbox"?i.checked:i.value===""?null:Number(i.value);
                await request(base+"/caps/"+role+"/"+p.key,"PUT",data);
                await load();notice("已保存");
            })));
        }
        if(!seen.size)panel.append(node("p","请先配置模型连接并选择翻译模型。"));
        panel.append(button("刷新连接",guarded(load)));
    }
    panel.ontoggle=()=>{if(panel.open)guarded(load)()};
}

export function visualTasks(onChange){
    const list=details("逐页翻译");
    list.className="visual panel";
    list.hidden=true;
    $("tasks-heading").after(list);
    let stamp, count=0;
    async function refresh(){
        const tasks=await request(base);
        const next=JSON.stringify(tasks);
        if(next===stamp)return;
        stamp=next;
        count=tasks.length;
        list.firstChild.textContent="逐页翻译 · "+tasks.length+" 篇";
        list.replaceChildren(list.firstChild,...tasks.map(t=>{
            const row=button(t.title || "文献 #"+t.paper,()=>parent.navigate("/desktop/papers/"+t.paper));
            row.append(node("small",t.status));
            return row;
        }));
        onChange();
    }
    guarded(refresh)();
    window.visibleInterval(guarded(refresh),5000);
    window.addEventListener("activate",guarded(refresh));
    return (show)=>{
        list.hidden=!show || !count;
        return !list.hidden;
    };
}
