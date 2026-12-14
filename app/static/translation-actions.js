import {api, button, node, notice, request, effortLabel} from "./desktop-common.js";

export function quoteText(q) {
    if (!q.batches) return "仅本地处理，无新增模型请求。";
    const names = [...new Set(q.models.map((m, i) => m.model+" · 思考强度 "+
        (q.reasoning?.[i]?.label || effortLabel(m.reasoning_effort))+" · 连接 v"+m.version))];
    const rate = q.input_rate == null || q.output_rate == null ? "费用暂无法估算" :
        "如已切换模型，请核对任务费率。每百万 token 输入 "+q.input_rate+" 元，输出 "+q.output_rate+" 元";
    return names.join("、")+" · "+q.ids.length+" 段，预计 "+q.batches+" 批。"+rate+"，"+
        (q.cost_limit == null ? "工作台不设金额上限" : "任务上限 "+q.cost_limit+" 元")+
        "。将向所选服务发送论文内容，可能产生费用。"+
        (q.unknown ? "有 "+q.unknown+" 次请求结果未知，请先核对用量，继续可能重复扣费。" : "");
}

export function translationActions(host, viewTranslation, refresh) {
    let paper, info, signature;
    const pending = new Set();
    const inReader = !viewTranslation;
    function reset() {
        paper = info = signature = null;
        host.replaceChildren();
    }
    function unavailable(id) {
        reset();
        host.append(node("small", "译文状态读取失败"), button("重试", () => refresh(id)));
    }
    function update(id, data) {
        paper = id;
        info = data;
        const readable = Boolean(data.files.draft || data.files.published);
        const job = data.visual_job;
        const stamp = JSON.stringify([id, readable, job, pending.has(id)]);
        if (signature === stamp) return;
        signature = stamp;
        host.replaceChildren();
        const busy = pending.has(id) || job?.running;
        const compileOnly = job && !job.complete && job.done === job.total;
        const label = busy ? (compileOnly ? "编译中…" : "翻译中…")
            : job?.complete ? "重新生成译文" : compileOnly ? "重新编译" : job ? "继续翻译" : "生成译文";
        const control = button(label, async () => {
            if (pending.has(id)) return;
            pending.add(id);
            update(id, data);
            try {
                await request(api + "/papers/" + id + "/visual/generate", "POST");
                notice(compileOnly ? "正在重新编译，必要时由审核 Agent 修复 TeX。" : "已开始逐页翻译，可在任务页查看进度。");
                await refresh(id, true);
            } catch (error) { notice(error.message, true); }
            finally {
                pending.delete(id);
                if (paper === id && info) update(id, info);
            }
        }, {class:"primary", id:"visual-open", title:"生成 PDF。编译失败时会将完整 TeX 和报错发送给终审模型自动修复，最多 3 轮，可能产生费用"});
        control.disabled = Boolean(busy);
        host.append(control);
        if (job && (!job.complete || job.running)) {
            host.append(node("small", job.status+" · "+job.done+"/"+job.total+" 页"));
            if (job.uncertain && !busy) host.append(node("small","上次请求结果未知，继续可能重复计费。"));
        }
        if (job?.running) host.append(button("停止", async () => {
            try { await request(api+"/papers/"+id+"/visual/stop","POST"); }
            catch (error) { notice(error.message,true); }
        }));
        if (readable && !inReader) host.append(button("查看译文", () => viewTranslation(id), {id:"detail-zh"}));
    }
    return {reset, update, unavailable};
}
