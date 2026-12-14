import {fetchJSON, jsonRequest, showMessage} from "./api.js";

const form = document.querySelector("#import-form");
const picker = document.querySelector("#files");
const submit = form.querySelector("button[type=submit]");
const selection = document.querySelector("#selection");
const errorBox = document.querySelector("#form-error");
const result = document.querySelector("#batch-result");
const filenameList = document.querySelector("#batch-files");
const summary = document.querySelector("#batch-summary");
const limit = Number(form.dataset.limit);

const labels = {
    queued: "排队", processing: "处理中", imported: "已入库",
    imported_with_todos: "已入库，有待办", duplicate: "重复",
    failed: "入库失败", needs_decision: "等待确认", skipped: "已跳过",
};
const stages = {
    validate: "文件校验", deduplicate: "内容指纹", parse_pdf: "提取文字与版面",
    publish: "写入文献库", detect_text_layer: "识别文字层", done: "入库处理完成",
    abstract_translate: "翻译作者摘要", reading_notes: "生成 AI 阅读笔记", organize_paper: "旧分类（已停用）",
    doi_verify: "核验 DOI",
};
let batchId = form.dataset.batch;
let timer;
let requestKey;

function setError(message = "") {
    showMessage(errorBox, message);
}

function element(tag, value, className) {
    const item = document.createElement(tag);
    item.textContent = value;
    if (className) item.className = className;
    return item;
}

function showBatch(batch) {
    result.hidden = false;
    summary.textContent = [
        "共 " + batch.total + " 份",
        ...Object.entries(batch.counts).filter(([, count]) => count).map(([state, count]) => labels[state] + " " + count),
    ].join(" · ");
    const rows = batch.files.map((file) => {
        const row = element("li", "", "paper-row");
        const info = element("div", "");
        const status = file.state === "needs_decision" ? "库内已有相同已核验 DOI 的论文，文件内容不同。" : stages[file.stage];
        info.append(element("strong", file.name), element("p", file.error?.message || status, "muted"));
        const actions = element("div", "", "result-actions");
        const color = {imported: "ok", imported_with_todos: "caution", failed: "danger"}[file.state] || "";
        actions.append(element("span", labels[file.state], "pill " + color));
        for (const action of file.actions) {
            if (action.type === "open_paper") {
                const link = element("a", file.state === "duplicate" ? "打开已有论文" : "打开论文");
                link.href = action.href;
                actions.append(link);
            } else if (action.type === "retry") {
                const button = element("button", action.label || "重试", "button secondary");
                button.type = "button";
                button.addEventListener("click", () => retryJob(action.job_id, button));
                actions.append(button);
            } else if (action.type === "duplicate_decision") {
                for (const [decision, label] of [["keep_separate", "单独入库"], ["skip", "跳过"]]) {
                    const button = element("button", label, "button secondary");
                    button.type = "button";
                    button.addEventListener("click", () => decideVersion(action.file_id, decision, actions));
                    actions.append(button);
                }
            }
        }
        row.append(info, actions);
        return row;
    });
    filenameList.replaceChildren(...rows);
}

async function poll(id = batchId) {
    clearTimeout(timer);
    if (!id) return;
    try {
        const batch = await fetchJSON("/api/v1/import-batches/" + id);
        if (String(id) !== String(batchId)) return;
        showBatch(batch);
        if (batch.state === "finished" || batch.state === "waiting_input") return;
    } catch {
        if (String(id) !== String(batchId)) return;
        result.hidden = false;
        summary.textContent = "暂时无法读取进度，正在重连。";
    }
    timer = setTimeout(() => poll(id), document.hidden ? 5000 : 1500);
}

async function retryJob(jobId, button) {
    button.disabled = true;
    try {
        await fetchJSON("/api/v1/jobs/" + jobId + "/retry", {
            method: "POST",
            headers: {"Content-Type": "application/json", "Idempotency-Key": crypto.randomUUID()},
            body: JSON.stringify({mode: "unfinished"}),
        });
        await poll();
    } catch (error) {
        setError(error.message);
        button.disabled = false;
    }
}

async function decideVersion(fileId, decision, actions) {
    const buttons = actions.querySelectorAll("button");
    buttons.forEach((button) => button.disabled = true);
    setError();
    try {
        await fetchJSON(`/api/v1/import-files/${fileId}/duplicate-decision`, jsonRequest("POST", {decision}));
        await poll();
    } catch (error) {
        setError(error.message);
        buttons.forEach((button) => button.disabled = false);
    }
}

picker.addEventListener("change", () => {
    requestKey = undefined;
    selection.textContent = Array.from(picker.files,f=>f.name+" · "+(f.size/1048576).toFixed(2)+" MiB").join("\n");
    setError(picker.files.length > limit ? "每批最多 " + limit + " 份 PDF，请分批提交。" : "");
});

form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!picker.files.length || picker.files.length > limit) {
        setError("请选择 1 至 " + limit + " 份 PDF。");
        return;
    }
    setError();
    submit.disabled = true;
    const data = new FormData(form);
    picker.disabled = true;
    requestKey ||= crypto.randomUUID();
    try {
        const accepted = await fetchJSON("/api/v1/import-batches", {
            method: "POST", headers: {"Idempotency-Key": requestKey}, body: data,
        });
        batchId = accepted.batch_id;
        history.replaceState(null, "", "/import?batch=" + batchId);
        form.reset();
        selection.textContent = "";
        requestKey = undefined;
        await poll();
    } catch (error) {
        setError(error.message);
    } finally {
        picker.disabled = false;
        submit.disabled = false;
    }
});

poll();
