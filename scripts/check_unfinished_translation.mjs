import assert from "node:assert/strict";
class Element {
    children = [];
    append(...nodes) { this.children.push(...nodes); }
    replaceChildren() { this.children = []; }
    setAttribute(key,value) { this[key] = value; }
    addEventListener(key,fn) { this[key] = fn; }
    showModal() { this.returnValue = "cancel"; this.close(); }
}
const elements = new Map();
globalThis.document = {
    createElement: () => new Element(), querySelector: () => null, addEventListener() {},
    getElementById(id) {
        if (!elements.has(id)) elements.set(id,new Element());
        return elements.get(id);
    }
};
const {translationActions} = await import("../app/static/translation-actions.js");
const host = new Element(), calls = [];
globalThis.fetch = async (url,options) => {
    calls.push([url,JSON.parse(options.body || "{}")]);
    return Response.json({models:[],ids:["a","b"],batches:1,cost_limit:null});
};
const view = translationActions(host,null,async()=>{});
const data = {files:{original:{version:"abc"}}, generation:3, started:true, state:"attention",missing:2};
view.update(1,data);
const button = host.children.find(n => n.textContent === "重新翻译全文");
assert.ok(button);
await button.click();
assert.deepEqual(calls,[["/api/v1/papers/1/tex",{}],["/api/v1/papers/1/tex/quote",
    {action:"regenerate",cost_limit:null,generation:3,fingerprint:"abc"}]]);
assert.match(elements.get("generate-copy").textContent,/保留人工校订/);
for (const patch of [{started:false},{state:"running"},{state:"paused",waiting:true}]) {
    view.update(1,{...data,...patch});
    assert.ok(!host.children.some(n=>n.textContent==="重新翻译全文"));
}
