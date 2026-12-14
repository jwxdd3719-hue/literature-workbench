import {fetchJSON, jsonRequest, showMessage} from "./api.js";

const body = document.querySelector("#body");
const content = body.querySelector("#body-content");
const message = body.querySelector("#translation-message");
const paperId = body.dataset.paperId;
const sectionId = Number(body.dataset.section) || null;
const params = new URLSearchParams();
if (sectionId) params.set("section", sectionId);
if (body.dataset.offset !== "0") params.set("offset", body.dataset.offset);
let timer;
let submitting = false;

async function refresh() {
    const response = await fetch("/papers/" + paperId + "/body-fragment?" + params, {cache: "no-store"});
    if (!response.ok) throw new Error("暂时无法读取翻译进度，正在重连。");
    const expanded = [...content.querySelectorAll("article details[open]")].map((node) => node.closest("article").id);
    content.innerHTML = await response.text();
    for (const id of expanded) {
        const details = document.getElementById(id)?.querySelector("details");
        if (details) details.open = true;
    }
}

async function poll() {
    clearTimeout(timer);
    try {
        await refresh();
        showMessage(message);
        if (!content.querySelector('[data-body-active="true"]')) return;
    } catch (error) {
        showMessage(message, error.message);
    }
    timer = setTimeout(poll, document.hidden ? 5000 : 1500);
}

body.addEventListener("click", async (event) => {
    const button = event.target.closest("[data-translate], [data-body-retry]");
    if (!button || submitting) return;
    submitting = true;
    button.disabled = true;
    clearTimeout(timer);
    try {
        if (button.dataset.bodyRetry) {
            const options = jsonRequest("POST", {mode: button.dataset.mode});
            options.headers["Idempotency-Key"] = crypto.randomUUID();
            await fetchJSON("/api/v1/jobs/" + button.dataset.bodyRetry + "/retry", options);
        } else {
            const scope = button.dataset.translate;
            const options = jsonRequest("POST", scope === "section" ? {scope, section_id: sectionId} : {scope});
            options.headers["Idempotency-Key"] = crypto.randomUUID();
            await fetchJSON("/api/v1/papers/" + paperId + "/translation-jobs", options);
            if (scope === "full" && sectionId) {
                location.assign("/papers/" + paperId + "#body");
                return;
            }
        }
        await poll();
    } catch (error) {
        showMessage(message, error.message);
        if (error.details?.paper_url) {
            const link = document.createElement("a");
            link.textContent = "打开当前任务";
            link.href = error.details.paper_url;
            message.append(" ", link);
        }
        button.disabled = false;
    } finally {
        submitting = false;
    }
});

if (content.querySelector('[data-body-active="true"]')) timer = setTimeout(poll, 1500);
