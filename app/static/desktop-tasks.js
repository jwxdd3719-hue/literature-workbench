import {visualTasks} from "./visual.js";
import {$, api, button, node, notice, request, effortLabel} from "./desktop-common.js";
import {taskButtons, translationTaskLabels} from "./desktop-translation.js";
import {operationNames, texStages, setupTex} from "./desktop-tex.js";

const groups = [
    ["running", "运行中"],
    ["waiting", "排队与等待重试"],
    ["attention", "需要处理"],
    ["paused", "已暂停"],
    ["recent", "近期结束"],
    ["deleted", "已删除记录"],
];
const types = {visual:"逐页翻译",research:"研究主题",
    audit: "参考文献审核", pdf_import: "PDF 导入解析", abstract_translate: "独立摘要翻译", reading_notes: "AI 阅读笔记",
    organize_paper: "旧分类（已停用）", doi_verify: "DOI 核验", export: "批量导出",
    retrieval_agent: "检索 Agent", translation_agent: "翻译 Agent", tex: "全文翻译",
};
const statuses = {
    ...translationTaskLabels, ...texStages, waiting_input: "待确认版本", failed: "失败",
    partial: "部分失败", interrupted: "已中断", skipped: "已跳过", succeeded: "已完成", compiled: "已编译待发布",
};
const stages = {research:{search:"公开题录检索",filter:"语句解析",evidence:"历史证据整理",reference:"参考体系草稿",classify:"模型分类",local:"本地匹配"},
    audit: {split:"检查粘连", doi:"补查子条目 DOI", merge:"核对重复"},
    pdf_import: {
        validate: "文件校验", deduplicate: "内容指纹", parse_pdf: "提取文字与版面",
        publish: "写入文献库", detect_text_layer: "识别文字层", doi_verify: "核验 DOI", done: "入库处理完成",
    },
    export: {write_files: "写入导出文件", archive: "生成 ZIP"},
    retrieval_agent: {lookup: "查书目", verify: "核验 DOI"},
    translation_agent: {metadata: "翻译题名、摘要和关键词"},
    tex: operationNames,
};
const counts = {papers:(done,total)=>done+" / "+total+" 篇",
    batches: (done,total) => `已审核 ${done} / ${total} 批`,
    segments: (done, total) => `已处理 ${done} / ${total} 段`,
    files: (done, total) => `已生成 ${done} / ${total} 个文件`,
    doi: (done, total) => `已处理 ${done} / ${total} 个核验条目`,
};
const actionNames = {revoke:"撤销授权",retry: "重试", pause: "暂停", resume: "继续"};

function groupSection(key, label) {
    const recent = key === "recent";
    const section = node(recent ? "details" : "section", "", {class: "panel task-group", hidden: ""});
    const heading = node(recent ? "summary" : "h2", label, {id: "tasks-" + key});
    const table = node("table", "", {"aria-labelledby": heading.id});
    const header = table.createTHead().insertRow();
    for (const name of ["关联文献", "任务类型", "当前阶段", "状态", "操作"]) {
        header.append(node("th", name, {scope: "col"}));
    }
    const body = table.createTBody();
    const scroll = node("div", "", {class: "task-table"});
    scroll.append(table);
    section.append(heading, scroll);
    $("task-groups").append(section);
    const all = node("input", "", {type:"checkbox", "aria-label":"选择" + label + "的可操作记录"});
    header.cells[0].prepend(all);
    return {section, body, all, heading, label};
}

function command(task, action) {
    if(task.source==="research")return request(api+"/research","POST",{session:task.researchSession,action:"control",run:task.id,command:action});
    if (task.source === "audit") return request(api + "/reference-audit","POST",{paper_ids:[task.paper_id]});
    if (task.source === "tex") return request(api + "/papers/" + task.paper_id + "/tex", "PATCH", {action});
    if (task.source === "agent") return request(api + "/agent-tasks", "POST", {
        paper_ids: [task.paper_id], retrieval: task.role === "retrieval",
        translation: task.role === "translation", retry_task_id: task.id,
    });
    return request(api + "/jobs/" + task.id + "/retry", "POST", {mode: "unfinished"});
}


// Only one advanced editor can be active in this workspace. Dispose its
// document controls together so old requests cannot populate another paper.
function translationDetails() {
    const template = $("tex-dialog").cloneNode(true);
    window.openTranslation = id => {
        const old = $("tex-dialog");
        if (old.open) {
            if (old.dataset.id === String(id)) return;
            if (window.unsavedTex?.() && !confirm("放弃尚未保存的校订？")) return;
            old.close();
        }
        window.unsavedTex = null;
        const panel = template.cloneNode(true);
        old.replaceWith(panel);
        panel.dataset.id = id;
        const mayClose = () => !window.unsavedTex?.() || confirm("放弃尚未保存的校订？");
        panel.querySelector("[data-dismiss]").onclick = () => { if (mayClose()) panel.close(); };
        panel.oncancel = e => { if (!mayClose()) e.preventDefault(); };
        panel.onclose = () => {
            if (panel.isConnected) window.unsavedTex = null;
        };
        const open = setupTex(id, [], (page, places) => {
            parent.locateOriginal(id, page, places);
        });
        open().catch(error => notice(error.message, true));
    };
    if (parent.pendingTranslation) {
        window.openTranslation(parent.pendingTranslation);
        parent.pendingTranslation = null;
    }
}

export function initTasks() {
    translationDetails();
    const panels = new Map(groups.map(([key, label]) => [key, groupSection(key, label)]));
    const records = new Map(), selected = new Set();
    const filter = $("task-type"), batch = $("task-batch"), warning = $("task-refresh");
    const empty = $("task-empty"), history = $("task-history");
    let latest, inFlight, removed = false, allHistory = false, submitting = false, epoch = 0;

    function sync() {
        for (const {body, all} of panels.values()) {
            const checks = [...body.querySelectorAll("input")];
            const count = checks.filter(c => c.checked).length;
            all.hidden = !checks.length;
            all.checked = count > 0 && count === checks.length;
            all.indeterminate = count > 0 && count < checks.length;
        }
        batch.textContent = (removed ? "恢复所选" : "删除所选") + (selected.size ? " (" + selected.size + ")" : "");
        batch.hidden = !selected.size;
        batch.disabled = !selected.size || submitting;
    }

    async function change(keys) {
        if (!keys.length || submitting) return;
        if (keys.length > 1000) { notice("每次最多处理 1000 条记录，请分批选择。",true); return; }
        const rows = keys.map(key => records.get(key)?.data).filter(Boolean);
        if (!rows.length) return;
        submitting = true;
        if (!removed) {
            const dialog = $("remove-dialog");
            dialog.returnValue = "";
            $("remove-count").textContent = "确定删除所选的 " + rows.length + " 条记录？";
            dialog.showModal();
            await new Promise(resolve => dialog.addEventListener("close", resolve, {once:true}));
            if (dialog.returnValue !== "ok") { submitting = false; sync(); return; }
        }
        const restore = removed;
        const library = latest.library;
        ++epoch;
        sync();
        try {
            const result = await request("/desktop/api/tasks/visibility", "POST", {
                library, restore, records:rows.map(({source,id,created_at,status,generation}) =>
                    ({source,id,created_at,status,generation}))
            });
            for (const key of keys) selected.delete(key);
            if (restore) {
                allHistory = true;
                panels.get("recent").section.open = true;
            }
            notice((restore ? "已恢复 " : "已移到“已删除” · ") + result.changed + " 条记录");
        } catch (error) {
            notice(error.message,true);
        } finally {
            submitting = false;
            await refresh();
            sync();
        }
    }

    async function operate(record, send) {
        if (record.pending || submitting) return;
        record.pending = true;
        const disable = () => record.row.querySelectorAll("button,input").forEach(b => b.disabled = record.pending);
        disable();
        try {
            await send();
            notice("操作已提交。");
        } catch (error) { notice(error.message,true); }
        finally {
            record.pending = false;
            disable();
            ++epoch;
            await refresh();
        }
    }

    function renderRow(task, key) {
        let record = records.get(key);
        if (!record) {
            const row = node("tr", "", {"data-task": key});
            for (let index = 0; index < 5; index++) row.insertCell();
            record = {row, pending:false};
            records.set(key, record);
        }
        const {row} = record;
        const stamp = JSON.stringify(task);
        if (stamp === record.stamp) return row;
        if (record.data?.status !== task.status || record.data?.generation !== task.generation) selected.delete(key);
        record.stamp = stamp;
        record.data = task;
        const [subject, type, stage, status, actions] = row.cells;
        const label = types[task.type] || task.type;
        const title = task.title || (task.paper_count ? task.paper_count + " 篇文献" : label);
        const isTex = task.source === "tex";
        const href = isTex ? "/desktop/papers/" + task.paper_id + (task.readable ? "?read=zh" : "") : task.href;
        subject.replaceChildren();
        if (removed || task.removable) {
            const check = node("input", "", {type:"checkbox","aria-label":"选择 " + title});
            check.checked = selected.has(key);
            check.onchange = () => {
                if (check.checked) selected.add(key); else selected.delete(key);
                sync();
            };
            subject.append(check);
        } else selected.delete(key);
        subject.append(href && !removed ? node("a",title,{href}) : node("span",title));
        if (task.created_at) subject.append(node("small",new Date(task.created_at).toLocaleString("zh-CN"),{class:"muted"}));
        if(task.source==="research")task.researchSession=latest.researchSession;
        type.textContent = label;
        stage.textContent = task.activity || stages[task.type]?.[task.stage] || "—";
        status.dataset.status = task.status;
        const audit = task.source==="audit" && ({attention:"待确认",needs_rebind:"待配置模型"})[task.status];
        status.replaceChildren(node("span",audit || statuses[task.status] || task.status,{class:"task-state"}));
        if (isTex && !task.stage && task.progress?.done<task.progress?.total) stage.textContent=task.sampled?"待确认续译":"待补译";
        const model = task.binding?.model || task.model;
        if (model || task.calls) {
            const info = node("details", "", {class:"task-info"});
            info.open = record.expanded || false;
            info.ontoggle = () => { if (info.isConnected) record.expanded = info.open; };
            info.append(node("summary", task.calls ? "模型与用量" : "模型"));
            if (model) info.append(node("small", model + (task.binding?.model ?
                " · "+effortLabel(task.binding.reasoning_effort, "旧版策略") : "")));
            if (task.calls) info.append(node("small","请求 "+task.calls+" · 用量 "+(task.tokens??"待核")+" · 预留 "+task.reserved+" 微单位"));
            stage.append(info);
        }
        const p = ["understanding","final_review"].includes(task.stage)?null:task.progress;
        if (p?.total) status.append(node("small",task.stage==="search"?p.done+" / "+p.total+" 次":counts[p.unit](p.done,p.total)));
        if (isTex && p) status.append(node("small",task.staged ? "已暂存 "+p.done+" / 待修复 "+task.failed_count+" / 尚未发送 "+task.unsent_count : "剩余 "+(p.total-p.done)+" 段 · 失败 "+task.failed_count+" 段"));
        if (task.unconfirmed) status.append(node("small",task.unconfirmed + " 项待确认疑点"));
        if (task.error?.message) status.append(node("small",task.error.message,{class:"warning"}));
        const wrap = node("div", "", {class:"actions"});
        if (!removed) {
            const submit = send => operate(record,send);
            wrap.append(...taskButtons(task.control,submit));
            if (isTex) {
                if (task.sample_count && p && p.done < p.total) {
                    const label = task.sampled || task.sample_count >= p.total-p.done ? "继续补译" : "先补译 "+task.sample_count+" 段";
                    wrap.append(button(label,()=>window.openTranslation(task.paper_id),{class:"primary"}));
                }
                wrap.append(button("译文详情",()=>window.openTranslation(task.paper_id)));
            }
            for (const action of task.actions) {
                if (action === "open") {
                    if (!isTex) wrap.append(node("a", task.type === "export" ? "查看文件" : "去处理",
                        {href:task.href,class:"button"}));
                } else if (actionNames[action]) {
                    if (isTex && action==="resume") { wrap.append(button("继续…",()=>window.openTranslation(task.paper_id))); continue; }
                    const label = action === "revoke" && task.source === "research" && task.stage === "local"
                        ? "取消本地匹配" : actionNames[action];
                    wrap.append(button(label,()=>submit(()=>command(task,action))));
                }
            }
        }
        if (removed || task.removable) {
            wrap.append(button(removed ? "恢复" : "删除", () => change([key]), {class:"record-action"}));
        }
        actions.replaceChildren(wrap);
        if (record.pending) row.querySelectorAll("button,input").forEach(b=>b.disabled=true);
        return row;
    }

    function render() {
        const visible = new Set();
        for (const [key, {section,body,heading,label}] of panels) {
            const items = (latest?.groups[key] || []).filter(t=>!filter.value || t.type===filter.value);
            section.hidden = !items.length;
            heading.textContent = (key === "recent" && allHistory ? "历史记录" : label) + " · " + items.length;
            let next = body.firstElementChild;
            for (const task of items) {
                const rowKey = task.source + ":" + task.id;
                visible.add(rowKey);
                const row = renderRow(task,rowKey);
                if (row === next) next = next.nextElementSibling;
                else body.insertBefore(row,next);
            }
            while (next) {
                const row = next;
                next = next.nextElementSibling;
                row.remove();
            }
        }
        for (const key of records.keys()) {
            if (!visible.has(key)) { records.delete(key); selected.delete(key); }
        }
        const hasTranslations = showVisual(!removed && (!filter.value || filter.value === "visual"));
        empty.hidden = hasTranslations || Boolean(visible.size);
        empty.textContent = !latest ? "正在读取…" : removed ? "没有已删除的记录。" :
            filter.value ? "此类型暂无任务。" : "当前文献库暂无任务。";
        history.hidden = removed || filter.value === "visual" || !latest || (!allHistory && latest.groups.recent?.length < 20);
        history.textContent = allHistory ? "仅显示近期记录" : "显示全部历史记录";
        sync();
    }

    function refresh() {
        if (submitting) return;
        if (inFlight?.epoch === epoch) return inFlight.promise;
        const seq = epoch;
        const promise = request("/desktop/api/tasks?removed=" + removed + "&history=" + allHistory).then(data=>{
            if (seq !== epoch) return;
            latest = data;
            warning.hidden = true;
            render();
        }).catch(() => {
            if (seq !== epoch) return;
            warning.textContent = "暂时无法刷新后台任务，将自动重试。";
            warning.hidden = false;
            warning.dataset.error = "true";
        }).finally(()=>{ if (inFlight?.epoch === seq) inFlight = null; });
        inFlight = {epoch:seq,promise};
        return promise;
    }

    function switchList(trash) {
        if (submitting) return;
        removed = trash;
        ++epoch;
        latest = null;
        selected.clear();
        $("task-current").setAttribute("aria-pressed", String(!trash));
        $("task-deleted").setAttribute("aria-pressed", String(trash));
        render();
        refresh();
    }
    for (const {body,all} of panels.values()) {
        all.onchange = () => {
            for (const check of body.querySelectorAll("input:not(:disabled)")) {
                const key = check.closest("tr").dataset.task;
                check.checked = all.checked;
                if (check.checked) selected.add(key); else selected.delete(key);
            }
            sync();
        };
    }
    for (const [type,label] of Object.entries(types)) filter.append(node("option",label,{value:type}));
    filter.onchange = () => { selected.clear(); records.clear(); render(); };
    batch.onclick = () => change([...selected]);
    history.onclick = () => {
        allHistory = !allHistory;
        panels.get("recent").section.open = true;
        ++epoch;
        refresh();
    };
    $("task-current").onclick = () => switchList(false);
    $("task-deleted").onclick = () => switchList(true);
    $("task-filter").hidden = false;
    window.addEventListener("activate", refresh);
    window.addEventListener("workbench-session", () => {
        ++epoch;
        selected.clear();
        refresh();
    });
    window.visibleInterval(() => { if (!document.hidden && !removed) refresh(); }, 2200);
    const showVisual = visualTasks(render);
    switchList(false);
}
