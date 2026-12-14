import assert from "node:assert/strict";
import {spawn} from "node:child_process";
import {mkdir, readFile, writeFile} from "node:fs/promises";
import http from "node:http";
import path from "node:path";
import {setTimeout as delay} from "node:timers/promises";

const [exe, installed, fixture, evidence] = process.argv.slice(2).map(value=>path.resolve(value));
const reasoningOnly = process.argv[6] === "--reasoning";
const automaticOnly = process.argv[6] === "--automatic";
const calls = [];
const mock = http.createServer(async (request,response)=>{
    const parts=[];
    for await(const part of request) parts.push(part);
    const body=JSON.parse(Buffer.concat(parts));
    const {items}=JSON.parse(body.messages[1].content);
    calls.push({model:body.model,items});
    if(items[0].title.includes("Failure")){
        response.writeHead(401,{"Content-Type":"application/json"}).end("{}");
        return;
    }
    const answers=items.map(item=>({id:item.id,core:item.candidates.find(node=>node.level===1).id,
        status:"matched",related:[],terms:[],alternatives:[],proposals:[]}));
    response.writeHead(200,{"Content-Type":"application/json"}).end(JSON.stringify({
        choices:[{finish_reason:"stop",message:{content:JSON.stringify({items:answers})}}],
        usage:{prompt_tokens:73,completion_tokens:27,total_tokens:100}
    }));
});

await mkdir(evidence,{recursive:true});
await new Promise(resolve=>mock.listen(0,"127.0.0.1",resolve));
const baseUrl="http://127.0.0.1:"+mock.address().port+"/v1";

async function until(check, label, timeout=30000){
    const end=Date.now()+timeout;
    while(Date.now()<end){
        const result=await check();
        if(result)return result;
        await delay(175);
    }
    throw Error("Timeout: "+label);
}

async function launch(program,profile){
    const socket=http.createServer();
    await new Promise(resolve=>socket.listen(0,"127.0.0.1",resolve));
    const port=socket.address().port;
    await new Promise(resolve=>socket.close(resolve));
    const child=spawn(program,["--profile",profile],{env:{...process.env,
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

async function upload(native,name){
    const encoded=(await readFile(path.join(fixture,name+".pdf"))).toString("base64");
    const batch=await native.js(`(async()=>{
        const form=new FormData();
        const bytes=Uint8Array.from(atob(${JSON.stringify(encoded)}),ch=>ch.charCodeAt(0));
        form.append("files",new File([bytes],${JSON.stringify(name+".pdf")},{type:"application/pdf"}));
        const session=doc().querySelector('meta[name="library-session"]').content;
        return inside("/api/v1/import-batches",{method:"POST",body:form,headers:{"X-Library-Session":session}});
    })()`);
    assert(batch.status_url,JSON.stringify(batch));
    await native.wait(`inside(${JSON.stringify(batch.status_url)}).then(v=>v.state==="finished")`,"import");
    return native.js(`inside(${JSON.stringify(batch.status_url)})`);
}

const profile=path.join(fixture,"profile");
let client;
try{
    if (reasoningOnly) {
        client = await launch(exe, profile);
        await client.js("navigate('/desktop/settings')");
        await client.wait("el('#model-config')?.getClientRects().length");
        await client.js(`el('#model-connection-name').value='隔离档位验收';
            el('#base-url').value='https://api.deepseek.com';
            el('#model-names').value='deepseek-flash\\nfixture-unknown';
            el('#model-key').value='fixture-never-send';el('#model-config').requestSubmit();void 0`);
        await client.wait("el('#model-status')?.textContent.includes('已保存 API Key')");
        await client.js("navigate('/desktop')");
        await client.wait("el('#primary-effort')?.options.length===5");
        const change = (selector, value) => client.js(`(() => {
            const select=el(${JSON.stringify(selector)});
            select.value=${JSON.stringify(value)};
            select.dispatchEvent(new select.ownerDocument.defaultView.Event('change'));
        })()`);
        const waitEffort = (role, value) => client.wait(
            `inside('/desktop/api/model-roles').then(v=>v.model_efforts.${role}.selection===${JSON.stringify(value)})`);
        await change("#primary-effort", "high");
        await client.wait("el('#primary-effort-confirm').open");
        await client.photo("RC5-authorization-confirmation");
        await client.js("tap('#primary-effort-confirm button[value=save]')");
        await waitEffort("primary", "high");
        await change("#translation-effort", "none");
        await waitEffort("translation", "none");
        for (const scale of [1, 1.25, 1.5, 1.75, 2]) {
            await client.cdp("Emulation.setDeviceMetricsOverride", {
                width: Math.round(1440 / scale), height: Math.round(960 / scale), deviceScaleFactor: scale, mobile:false
            });
            await client.wait("el('#primary-effort')?.getBoundingClientRect().width");
            assert(await client.js(`(() => {
                const controls = ['#primary-model','#primary-effort','#translation-model','#translation-effort'].map(el);
                const boxes = controls.map(control => control.getBoundingClientRect());
                return boxes.every(box => box.left >= 0 && box.right <= doc().documentElement.clientWidth + 1 &&
                    box.width >= 30 && box.height >= 20) && boxes.every((a, i) => boxes.slice(i + 1).every(
                    b => a.right <= b.left || b.right <= a.left || a.bottom <= b.top || b.bottom <= a.top));
            })()`), `controls at ${scale * 100}%`);
            await client.photo("RC5-library-scale-" + Math.round(scale * 100));
        }
        await client.cdp("Emulation.clearDeviceMetricsOverride");
        const options = await client.js("[...el('#translation-model').options].map(o=>o.value)");
        await change("#translation-model", options[1]);
        await client.wait("el('#translation-effort').options.length===1 && el('#translation-effort').disabled");
        await change("#translation-model", options[0]);
        await client.wait("el('#translation-effort').value==='none' && !el('#translation-effort').disabled");
        await client.close();
        client = await launch(exe, profile);
        await client.js("navigate('/desktop')");
        await client.wait("el('#primary-effort')?.value==='high' && el('#translation-effort')?.value==='none'");
        await change("#translation-effort", "legacy");
        await waitEffort("translation", "legacy");
        assert.equal(calls.length, 0);
        console.log("PASS RC5 WebView2 selectors, confirmation, same-model roles, compatibility, restart, reset, and viewport scales.");
    } else {
    if (!automaticOnly) {
    client=await launch(installed,profile);
    await client.js("navigate('/desktop/research')");
    await client.wait("el('#rs-revoke')?.textContent==='关闭自动分析'");
    assert.equal(await client.js("el('#rs-enable')===null"),true);
    await client.photo("RC2-installed-close-only");
    await client.close();
    }
    client=null;

    client=await launch(exe,profile);
    const status=()=>client.js("inside('/api/v1/research/automatic')");
    const go=async url=>{await client.js(`navigate(${JSON.stringify(url)})`)};
    await go("/desktop/research");
    await client.wait("el('#rs-auto-error')?.textContent.includes('未配置主模型')");
    await client.js("tap('#rs-enable')");
    await client.photo("RC5-unconfigured");
    await upload(client,"History");
    assert.equal(calls.length,0);

    await go("/desktop/settings");
    await client.wait("el('#model-config')?.getClientRects().length");
    await client.js(`el('#model-connection-name').value='隔离模拟服务';
        el('#base-url').value=${JSON.stringify(baseUrl)};
        el('#model-names').value='fixture-classify\\nfixture-translate';
        el('#model-key').value='fixture-loopback-only';el('#model-config').requestSubmit();void 0`);
    await client.wait("el('#model-status')?.textContent.includes('已保存 API Key')");
    await go("/desktop");
    await client.wait("el('#translation-model')?.options.length===2");
    await client.js(`const select=el('#translation-model');
        select.selectedIndex=1;
        select.dispatchEvent(new select.ownerDocument.defaultView.Event('change'));void 0`);
    await client.wait("inside('/desktop/api/model-roles').then(v=>v.model_roles.translation.model==='fixture-translate')");
    await client.photo("RC5-model-bindings");
    await go("/desktop/research");
    await client.wait("el('#rs-auto-error')?.textContent.includes('尚未配置费率')");
    await client.js("tap('#rs-billing')");
    await client.wait(`el('dialog[open] [aria-label="费率来源或账单版本"]')`);
    await client.cdp("Page.enable");
    await client.js(`const date=new Date(Date.now()+86400000);
        const fields={"费率来源或账单版本":"隔离模拟费率","费率币种":"CNY","单次费用上限（微单位）":"20000",
            "共享月额度（微单位）":"200000","共享每月请求上限":"20","单次最大输出 Token":"1024",
            "费率有效至（本地时间）":new Date(date.getTime()-date.getTimezoneOffset()*60000).toISOString().slice(0,16)};
        for(const [key,value] of Object.entries(fields))el('dialog[open] [aria-label="'+key+'"]').value=value;
        setTimeout(()=>[...doc().querySelectorAll('dialog[open] button')]
            .find(control=>control.textContent==="保存主模型费率").click(),100);void 0`);
    await until(async()=>{
        try{await client.cdp("Page.handleJavaScriptDialog",{accept:true});return true}catch{return false}
    },"tariff confirmation");
    await until(async()=>(await status()).plan?.rate.maximum===20000,"tariff persistence");
    await client.js("el('dialog[open]').close()");
    await client.js("tap('#rs-billing')");
    await client.wait(`el('dialog[open] [aria-label="本库月限额微单位"]')`);
    const setBudget=cap=>client.js(`(() => {
        el('dialog[open] [aria-label="本库月限额微单位"]').value=${JSON.stringify(String(cap))};
        el('dialog[open] [aria-label="本库每月请求上限"]').value='20';
        [...doc().querySelectorAll('dialog[open] button')].find(button=>button.textContent==='保存本库额度').click()
    })()`);
    await setBudget(10000);
    await until(async()=>(await status()).error?.includes("额度不足"),"insufficient quota");
    await client.js("el('dialog[open]').close();tap('#rs-enable')");
    await client.wait("el('#rs-auto-error')?.textContent.includes('额度不足') && !el('dialog[open]')");
    await client.photo("RC5-budget-blocked");
    await client.js("tap('#rs-billing')");
    await client.wait(`el('dialog[open] [aria-label="本库月限额微单位"]')`);
    await setBudget(200000);
    await until(async()=>(await status()).can_enable,"restored budget");
    await client.js("el('dialog[open]').close()");
    const toggleOn=async(screenshot)=>{
        await client.wait("el('#rs-enable') && !el('#rs-enable').hidden && !el('#rs-enable').disabled");
        await client.js("tap('#rs-enable')");
        await client.wait(`el('dialog[open][aria-label="开启自动分析"]')`);
        if(screenshot)await client.photo("RC5-auto-consent");
        await client.js("tap('dialog[open] button.primary')");
        await until(async()=>(await status()).state==="on","confirmed enable");
    };
    const toggleOff=async()=>{
        await client.wait("el('#rs-revoke') && !el('#rs-revoke').hidden");
        await client.js("tap('#rs-revoke')");
        await until(async()=>(await status()).state==="off","confirmed disable");
    };
    await client.wait("el('#rs-auto-status')?.textContent.includes('未授权') && el('#rs-auto-error').textContent===''");
    await client.photo("RC5-auto-off");
    await toggleOn(true);
    await client.wait("el('#rs-auto-status').textContent.includes('已开启')");
    await client.photo("RC5-auto-on");
    await toggleOff();
    await toggleOn();
    await toggleOff();
    await toggleOn();
    await client.close();
    client=await launch(exe,profile);
    await go("/desktop/research");
    await client.wait("el('#rs-auto-status')?.textContent.includes('已开启')");
    assert.equal(await client.js("inside('/desktop/api/model-roles').then(v=>v.model_roles.translation.model)"),"fixture-translate");
    assert.equal(calls.length,0);
    await upload(client,"Fresh");
    await until(()=>calls.length===1,"new paper request");
    await client.wait("inside('/api/v1/research/automatic').then(v=>v.pending===0 && v.latest)");
    assert.equal(calls[0].model,"fixture-classify");
    assert.equal(Object.keys(calls[0].items[0]).sort().join(","),"abstract,author_keywords,candidates,id,title");
    assert(!JSON.stringify(calls[0]).includes("PRIVATE_BODY_MARKER"));
    const duplicate=await upload(client,"Fresh");
    assert(JSON.stringify(duplicate).includes("duplicate"));
    await delay(2400);
    assert.equal(calls.length,1);
    await upload(client,"Failure");
    await client.wait("el('#rs-auto-status')?.textContent.includes('已暂停') && el('#rs-auto-error').textContent.includes('身份验证')");
    await client.photo("RC5-auto-paused");
    await upload(client,"Recovery");
    await toggleOn();
    await until(()=>calls.length===3,"resumed without replay");
    assert.deepEqual(calls.map(call=>call.items[0].title.split(" ")[0]),["Fresh","Failure","Recovery"]);
    await toggleOff();
    await upload(client,"After close");
    await delay(2300);
    assert.equal(calls.length,3);
    await toggleOn();
    await go("/desktop/settings");
    await client.wait("el('#model-config')?.getClientRects().length");
    const oldDocument=await client.js("performance.timeOrigin");
    await client.js(`[...doc().querySelectorAll('nav button')].find(button=>button.textContent==='文献库管理').click();
        el('#library-path').value=${JSON.stringify(path.join(fixture,"second-library"))};
        el('#open-library').requestSubmit(el('#open-library [value="open"]'));void 0`);
    await client.wait(`performance.timeOrigin!==${oldDocument} && typeof navigate==='function'`,"library switch");
    await client.ready();
    await go("/desktop/research");
    await client.wait("el('#rs-auto-status')?.textContent.includes('已关闭')");
    await client.photo("RC5-second-library-off");
    await go("/desktop/settings");
    await client.wait("el('#model-config')?.getClientRects().length");
    const secondDocument=await client.js("performance.timeOrigin");
    await client.js(`[...doc().querySelectorAll('nav button')].find(button=>button.textContent==='文献库管理').click();
        el('#library-path').value=${JSON.stringify(path.join(fixture,"primary-library"))};
        el('#open-library').requestSubmit(el('#open-library [value="open"]'));void 0`);
    await client.wait(`performance.timeOrigin!==${secondDocument} && typeof navigate==='function'`,"switch back");
    await client.ready();
    await go("/desktop/research");
    await client.wait("el('#rs-auto-status')?.textContent.includes('已开启')");
    console.log("PASS setup, gates, toggle cycle, restart, new-only, payload, duplicate, provider failure, recovery, close, library isolation.");
    }
}finally{
    if(client)await client.close();
    mock.close();
}
