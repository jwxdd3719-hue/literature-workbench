import {node, effortLabel} from "./desktop-common.js";

const usagePhases = {understanding:"论文理解",final_review:"全文终审",translation: "首次翻译", retry: "重试", review: "审查"};
const usageSources = {api: "API 实际值", estimate: "本地估算", unknown: "无回执，未知"};
const format = new Intl.NumberFormat("zh-CN");
const cny = new Intl.NumberFormat("zh-CN", {style: "currency", currency: "CNY", maximumFractionDigits: 6});

export function renderUsage(task, rows, rawBindingLabel) {
    const stats = task.usage || {};
    const table = node("table", "", {class: "tex-usage-table"});
    const head = table.createTHead().insertRow();
    for (const title of ["阶段", "来源", "请求", "输入 token", "输出 token", "推理 token", "总 token", "估算费用（人民币）"]) {
        head.append(node("th", title, {scope: "col"}));
    }
    const body = table.createTBody();
    for (const [phase, title] of Object.entries(usagePhases)) {
        for (const [source, label] of Object.entries(usageSources)) {
            const data = stats[phase]?.[source];
            if (!data || !(data.requests ?? data.count)) continue;
            const row = body.insertRow();
            const tokens = [data.input_tokens, data.output_tokens, data.reasoning_tokens, data.total_tokens];
            row.append(...[title, label, format.format(data.requests ?? data.count ?? 0),
                ...tokens.map((value) => value != null && source !== "unknown" ? format.format(value) : "未知"),
                data.cost != null && source !== "unknown" ? cny.format(data.cost) : "—"]
                .map((value) => node("td", value)));
        }
    }
    rows.className = "tex-overflow";
    rows.replaceChildren(body.rows.length ? table : node("p", "尚无模型请求记录。"));
    if (task.cost_limit != null) rows.append(node("p", "旧任务上限（确认翻译后取消） " + cny.format(task.cost_limit)));
    rows.append(node("small", "本页仅统计当前 TeX 任务。推理 token 已计入输出。无回执的请求请核对服务商账单。"));
    const last = task.requests?.at(-1);
    if (last?.error_code === "MODEL_TIMEOUT") {
        rows.prepend(node("p", "上次请求超时 · " + new Date(last.created_at).toLocaleString("zh-CN") +
            " · " + last.binding.model + " · " + last.ids.length +
            " 段。扣费未知，请核对服务商用量。补译会重新发送缺失内容，可能再次计费。"));
    }
    const details = node("details");
    if (task.requests?.length) {
        details.append(node("summary", "逐请求记录（" + task.requests.length + "）"));
        const calls = node("ol");
        details.addEventListener("toggle", () => {
            if (!details.open || calls.children.length) return;
            for (const entry of task.requests) {
                const tokens = [entry.input_tokens, entry.output_tokens, entry.reasoning_tokens, entry.total_tokens]
                    .map((value) => value == null ? "暂无数据" : format.format(value));
                const params = entry.reasoning_parameters;
                const selected = params?.thinking?.type === "disabled" ? "none" :
                    params?.reasoning_effort || entry.binding?.reasoning_effort;
                calls.append(node("li", [usagePhases[entry.phase], usageSources[entry.source], rawBindingLabel(entry.binding),
                    "思考强度 " + effortLabel(selected, params ? "服务商默认" : "旧版策略"),
                    "输入 " + tokens[0] + " / 输出 " + tokens[1] + " / 推理 " + tokens[2] + " / 总计 " + tokens[3],
                    entry.reserved_output && "输出上限 " + format.format(entry.reserved_output),
                    entry.ids?.length ? entry.ids.length + " 段" : null,
                    entry.finish_reason === "length" ? "已达输出长度上限" : entry.error_code, entry.created_at].filter(Boolean).join(" · ")));
            }
        });
        details.append(calls);
        rows.append(details);
    }
}
