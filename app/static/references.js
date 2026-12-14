import {fetchJSON, jsonRequest, showMessage} from "./api.js";

const panel = document.querySelector("#references");
const content = panel.querySelector("#reference-content");
const message = panel.querySelector("#doi-message");
let timer;

async function refresh() {
    clearTimeout(timer);
    try {
        const response = await fetch(`/papers/${panel.dataset.paperId}/reference-fragment`, {cache: "no-store"});
        if (!response.ok) throw new Error("暂时无法读取 DOI 进度。");
        content.innerHTML = await response.text();
        showMessage(message);
        if (!content.querySelector('[data-doi-active="true"]')) return;
    } catch (error) {
        showMessage(message, error.message);
    }
    timer = setTimeout(refresh, document.hidden ? 5000 : 1500);
}

panel.addEventListener("click", async (event) => {
    const button = event.target.closest("[data-doi-retry]");
    if (!button) return;
    button.disabled = true;
    clearTimeout(timer);
    try {
        const options = jsonRequest("POST", {mode: button.dataset.mode});
        options.headers["Idempotency-Key"] = crypto.randomUUID();
        await fetchJSON(`/api/v1/jobs/${button.dataset.doiRetry}/retry`, options);
        await refresh();
    } catch (error) {
        showMessage(message, error.message);
        button.disabled = false;
    }
});

if (content.querySelector('[data-doi-active="true"]')) timer = setTimeout(refresh, 1500);
