import {$, request, notice} from "./desktop-common.js";

const url = "/desktop/api/model-roles";
const scopes = {
    primary: "文献分析、初筛、分类建议、主题建议、筛选、参考体系和参考文献审核",
    understanding:"论文理解与术语", final_review:"全文单次终审",
    translation: "全文翻译、补译、重译和译文审查"
};
const hints = {
    legacy: "恢复原版本的任务策略，部分任务使用服务商默认档位。",
    none: "适合直接翻译或简单提取，可减少推理用量。",
    minimal: "适合简单任务，优先考虑响应速度。",
    low: "适合常规翻译和分类，兼顾速度与推理。",
    medium: "适合需要比较多条线索的分析。",
    high: "适合复杂分析或审查，可能增加推理用量和等待时间。",
    xhigh: "适合需要多步核对的任务，可能增加用量和费用。",
    max: "适合最高复杂度任务，可能明显增加用量、费用和等待时间。"
};

export function initModelRoles(initial) {
    let state = initial, saving = false, sequence = 0;
    const reauthorize = $("primary-reauthorize"), confirm = $("primary-effort-confirm");
    reauthorize.onclick = () => parent.navigate("/desktop/research");
    const controls = Object.entries(scopes).map(([role, scope]) => {
        const select = $(role+"-model"), effort = $(role+"-effort");
        async function save(change) {
            saving = true;
            ++sequence;
            controls.forEach(c => { c.select.disabled = true; c.effort.disabled = true; });
            try { await change(); }
            catch (err) {
                notice(err.message, true);
                state = await request(url).catch(() => state);
            } finally {
                saving = false;
                render();
            }
        }
        select.onchange = () => {
            if (saving || !select.value) return;
            save(async () => {
                state = await request(url, "PUT", {role, binding: JSON.parse(select.value),
                    previous: state.model_roles[role]});
                notice("已保存模型，下一项新任务生效。");
            });
        };
        effort.onchange = () => {
            const previous = state.model_efforts[role]?.selection, value = effort.value;
            if (saving || !previous || previous === value) return;
            save(async () => {
                if (role === "primary") {
                    confirm.returnValue = "cancel";
                    const closed = new Promise(resolve => confirm.addEventListener("close", resolve, {once: true}));
                    confirm.showModal();
                    await closed;
                    if (confirm.returnValue !== "save") return;
                }
                state = await request("/desktop/api/model-effort", "PUT", {role, binding: state.model_roles[role],
                    previous, effort: value, confirmed: role === "primary"});
                if (role === "primary") reauthorize.hidden = false;
                notice("已保存思考强度，下一项新任务生效。");
            });
        };
        return {role, scope, select, effort};
    });

    function render() {
        for (const {role, scope, select, effort} of controls) {
            const chosen = state.model_roles[role];
            select.replaceChildren();
            let active, available = false;
            for (const entry of state.model_connections) {
                const group = document.createElement("optgroup");
                group.label = entry.name;
                for (const model of entry.models) {
                    const {connection_id, version} = entry;
                    const option = new Option(model + (entry.has_key ? "" : "（未配置密钥）"),
                        JSON.stringify({connection_id, version, model}));
                    option.disabled = !entry.has_key;
                    available ||= entry.has_key;
                    if (chosen?.connection_id === connection_id && chosen.version === version && chosen.model === model)
                        active = option;
                    group.append(option);
                }
                select.append(group);
            }
            if (!active) {
                active = new Option(chosen ? "模型失效，请重选" : "请先添加模型连接", "");
                active.disabled = true;
                select.prepend(active);
            }
            active.selected = true;
            if (role === "primary") {
                const summary = $("library-model").querySelector("summary");
                summary.textContent = chosen ? "主模型 · " + active.text : "主模型";
                summary.title = active.text;
            }
            select.disabled = !available;
            select.title = [active.parentElement.label, active.text, scope].filter(Boolean).join(" · ");
            const policy = state.model_efforts?.[role];
            const options = policy?.options || [{value: "legacy", label: "沿用原策略"}];
            effort.replaceChildren(...options.map(({label, value}) => {
                const option = new Option(label, value);
                option.title = hints[value];
                return option;
            }));
            const selected = policy?.selection || "legacy";
            if (![...effort.options].some(option => option.value === selected)) {
                const invalid = new Option("档位已失效", selected);
                invalid.disabled = true;
                effort.prepend(invalid);
            }
            effort.value = selected;
            effort.disabled = active.disabled || (options.length < 2 && selected === "legacy");
            effort.title = options.length < 2 && selected === "legacy" ?
                "此连接暂无已核实的可选档位，使用兼容模式。" : hints[selected] || "请选择受支持的思考强度。";
        }
    }
    render();
    window.addEventListener("activate", async () => {
        if (saving) return;
        const id = ++sequence;
        const fresh = await request(url).catch(() => null);
        if (fresh && id === sequence) {
            state = fresh;
            render();
        }
    });
}
