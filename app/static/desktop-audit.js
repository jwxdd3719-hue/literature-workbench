import {api, button, node, notice, request, effortLabel} from "./desktop-common.js";

export async function estimate(ids) {
    const r = await request(api + "/reference-audit", "POST", {paper_ids:ids, preview:true});
    return r.papers + " 篇 · 当前 " + r.references + " 条书目 · " + r.model +
        (r.reasoning ? " · 思考强度 " + r.reasoning.label : "") +
        "。两轮审核可能多次调用模型，仅发送书目和边界信息。";
}

export async function review(ids, retrieve=false) {
    const label = retrieve ? "查参考文献和 DOI，完成后审核" : "补审参考文献，跳过空书目并复用已审结果";
    if (!confirm(label + "？\n" + await estimate(ids))) return;
    const r = retrieve ? await request(api + "/agent-tasks","POST",{paper_ids:ids,retrieval:true,translation:false})
        : await request(api + "/reference-audit","POST",{paper_ids:ids});
    notice(r.skipped === ids.length ? "所选论文暂无书目。" : "已提交，可在后台任务中查看进度。");
}

export function auditPanel(header, paperId, audit, refresh, navigate) {
    const act = fn => async () => {
        try { await fn(); await refresh(); } catch (error) { notice(error.message,true); }
    };
    const retry = audit && ["configuration","failed"].includes(audit.state);
    header.append(button(retry ? "继续审核" : "补审参考文献",act(() => review([paperId]))));
    if (!audit) return;
    const a = audit;
    const active = ["running","queued"].includes(a.state);
    header.append(node("p", [active ? a.stage + " " + a.done + "/" + a.total : a.label, a.model,
        "思考强度 " + effortLabel(a.binding?.reasoning_effort, "旧版策略"), a.error].filter(Boolean).join(" · "),
        {class:a.pending || a.error ? "badge warn" : "badge"}));
    if (a.history.length) header.append(node("p", "拆开 " + a.splits + " 条，拆出 " + a.children + " 篇 · 合并 " +
        a.merges + " 组 · 待确认 " + a.pending + " 项"));
    const decide = (key,choice) => act(async () => {
        if (choice === "reset" && !confirm("恢复到本轮审核之前？本轮人工决定也会撤销。")) return;
        await request(api + "/papers/" + paperId + "/reference-audit","PATCH",{version:a.version,key,choice});
    });
    const records = node("details");
    records.append(node("summary","变更记录与用量"));
    for (const u of a.usage) {
        records.append(node("p", (u.stage==="split"?"检查粘连":"核对重复") + " · " + u.model + " · " + u.calls +
            " 次 · 输入 " + (u.tokens_in ?? "暂无数据") + " / 输出 " + (u.tokens_out ?? "暂无数据") +
            " / 推理 " + (u.reasoning_tokens ?? "暂无数据") + " token · " +
            ({api:"服务返回",estimate:"估算",unknown:"未返回用量"})[u.source]));
    }
    if (a.usage.length) {
        const inputs = ["输入单价","输出单价"].map(label => node("input","",{type:"number",min:0,step:"any",placeholder:label,"aria-label":label}));
        const price = node("output");
        const rates = node("div","每百万 token 单价（按本次审核估算费用）",{class:"audit-rates"});
        rates.append(...inputs,price);
        rates.oninput = () => {
            const [i,o] = inputs.map(e=>e.valueAsNumber);
            price.textContent = i>=0 && o>=0 ? "已知用量费用 " + (a.usage.reduce((v,u)=>v+i*u.tokens_in+o*u.tokens_out,0)/1e6).toFixed(5) : "";
        };
        records.append(rates);
    }
    for (const h of a.history) {
        const entry = node("details");
        entry.append(node("summary","v" + h.id + " · " + h.action + " · " + h.created_at + " UTC"));
        entry.addEventListener("toggle",async ()=>{
            if (!entry.open || entry.children.length>1) return;
            try {
                const snapshot = await request(api + "/papers/" + paperId + "/reference-audit/" + h.id);
                const list = node("ol");
                for (const change of snapshot.changes) entry.append(node("p",
                    ({auto:"自动采纳",accept:"人工确认",pending:"待确认",keep:"保留原条目"})[change.choice] + " · " + change.reason));
                for (const text of snapshot.citations) list.append(node("li",text));
                entry.append(list);
            } catch (error) { notice(error.message,true); }
        });
        records.append(entry);
    }
    if (a.version && a.changes.length) records.append(button("恢复本次审核前",decide("","reset")));
    for (const c of a.changes) {
        const pending = c.choice==="pending";
        const kept = c.choice==="keep";
        const name = {split:"拆分",merge:"合并",margin:"排除杂项"}[c.kind];
        const title = pending ? {split:"疑似粘连",merge:"疑似重复",margin:"疑似杂项"}[c.kind] :
            (kept ? "已保留原条目" : (c.choice==="auto"?"自动":"人工") + name);
        const item = node("details","",{class:"audit-record"});
        item.append(node("summary",title + " · " + c.sources.map(r=>r.ordinal).join("、")),node("p",c.reason));
        const pair = node("div","",{class:"audit-pair"});
        for (const r of c.sources) {
            const part = node("div");
            part.append(node("p", r.raw_citation), node("small",[r.bibliography_source, r.verified_doi || r.raw_doi, r.year].filter(Boolean).join(" · ")));
            const loc = JSON.parse(r.locations_json);
            for (const page of new Set(loc.map(p=>p.page))) part.append(button("原页 " + page,()=>navigate(page,loc)));
            pair.append(part);
        }
        item.append(pair);
        for (const r of c.children || []) item.append(node("p","切点 " + r.slice[0] + " · " + r.raw_citation));
        if (a.version) {
            if ((kept || pending) && (c.kind!=="split" || c.cuts.length)) item.append(button(name,decide(c.key,"accept")));
            if (!kept) item.append(button(pending ? (c.kind==="merge"?(c.sources.length===2?"保留两条":"保留各条"):"保留原条目") : "撤销"+name,decide(c.key,"keep")));
        }
        (pending ? header : records).append(item);
    }
    header.append(records);
}
