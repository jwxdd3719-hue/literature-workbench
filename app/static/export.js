import {fetchJSON, jsonRequest, showMessage} from "./api.js";

const storageKey = "workbench-export-selection";
const selectors = [...document.querySelectorAll("[data-export-paper]")];
const open = document.querySelector("#open-export");
const clear = document.querySelector("#clear-export");
const dialog = document.querySelector("#export-dialog");
const form = document.querySelector("#export-form");
const options = document.querySelector("#export-options");
const summary = document.querySelector("#export-summary");
const message = document.querySelector("#export-error");
const submit = form.querySelector("button[type=submit]");
const close = document.querySelector("#cancel-export");
const selected = new Set(JSON.parse(sessionStorage.getItem(storageKey) || "[]"));
let submission;

function syncSelection() {
    for (const box of selectors) box.checked = selected.has(box.dataset.exportPaper);
    document.querySelector("#export-selection").textContent = `已选 ${selected.size} 篇`;
    open.disabled = selected.size === 0;
    clear.hidden = selected.size === 0;
    sessionStorage.setItem(storageKey, JSON.stringify([...selected]));
}

for (const box of selectors) box.addEventListener("change", () => {
    if (box.checked) selected.add(box.dataset.exportPaper);
    else selected.delete(box.dataset.exportPaper);
    syncSelection();
});
clear.addEventListener("click", () => { selected.clear(); syncSelection(); });
close.addEventListener("click", () => dialog.close());

function renderChoices(papers) {
    options.replaceChildren();
    for (const paper of papers) {
        const group = document.createElement("fieldset");
        const legend = document.createElement("legend");
        legend.textContent = paper.title;
        group.append(legend);
        for (const scope of paper.scopes) {
            const label = document.createElement("label");
            const box = document.createElement("input");
            box.type = "checkbox";
            box.disabled = !scope.enabled;
            box.value = JSON.stringify({paper_id: paper.paper_id, scope: scope.scope, section_id: scope.section_id});
            const state = scope.enabled ? `已译 ${scope.available}/${scope.total} 段` : scope.reason;
            label.append(box, ` ${scope.title} · ${state}`);
            group.append(label);
        }
        options.append(group);
    }
}

open.addEventListener("click", async () => {
    submission = null;
    summary.textContent = `已选 ${selected.size} 篇。ZIP 包含阅读笔记及 CSV 索引。`;
    submit.disabled = true;
    showMessage(message);
    dialog.showModal();
    if (!options) {
        submit.disabled = false;
        return;
    }
    options.textContent = "正在加载可用译文。";
    try {
        const info = await fetchJSON("/api/v1/export-options", jsonRequest("POST", {paper_ids: [...selected].map(Number)}));
        renderChoices(info.items);
        submit.disabled = false;
    } catch (error) {
        options.replaceChildren();
        showMessage(message, error.message);
    }
});

form.addEventListener("submit", async (event) => {
    event.preventDefault();
    submit.disabled = true;
    const body = {paper_ids: [...selected].map(Number)};
    if (options) {
        body.translations = [...options.querySelectorAll("input:checked")].map((box) => JSON.parse(box.value));
        body.include_revision_history = document.querySelector("#include-revision-history").checked;
    }
    const request = jsonRequest("POST", body);
    if (submission?.body !== request.body) submission = {body: request.body, key: crypto.randomUUID()};
    request.headers["Idempotency-Key"] = submission.key;
    try {
        const receipt = await fetchJSON("/api/v1/exports", request);
        location.assign(receipt.page_url);
    } catch (error) {
        showMessage(message, error.message);
        submit.disabled = false;
    }
});

syncSelection();
