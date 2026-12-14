import {fetchJSON, jsonRequest, showMessage} from "./api.js";

const result = document.querySelector("#export-result");
const status = document.querySelector("#export-status");
const message = document.querySelector("#export-message");
let timer;
let submitting = false;

let suspended=false;
window.addEventListener("resume-export",()=>{if(suspended){suspended=false;refresh()}});
async function refresh() {
    if(window.frameElement?.hidden){suspended=true;return}
    clearTimeout(timer);
    try {
        const response = await fetch(`/exports/${result.dataset.exportId}/fragment`, {cache: "no-store"});
        if (!response.ok) throw new Error("暂时无法读取导出进度，正在重连。");
        status.innerHTML = await response.text();
        showMessage(message);
        if (!status.querySelector('[data-export-active="true"]')) return;
    } catch (error) {
        showMessage(message, error.message);
    }
    timer = setTimeout(refresh, document.hidden ? 5000 : 1000);
}

result.addEventListener("click", async (event) => {
    const button = event.target.closest("[data-export-retry]");
    if (!button || submitting) return;
    submitting = true;
    button.disabled = true;
    const body = {mode: button.dataset.mode};
    if (button.dataset.file) body.file = button.dataset.file;
    const request = jsonRequest("POST", body);
    request.headers["Idempotency-Key"] = crypto.randomUUID();
    try {
        await fetchJSON(`/api/v1/jobs/${button.dataset.exportRetry}/retry`, request);
        await refresh();
    } catch (error) {
        showMessage(message, error.message);
        button.disabled = false;
    } finally {
        submitting = false;
    }
});

if (status.querySelector('[data-export-active="true"]')) timer = setTimeout(refresh, 1000);
