import {fetchJSON, jsonRequest, showMessage} from "./api.js";

const review = document.querySelector("#initial-review");
const paperId = review.dataset.paperId;
const api = "/api/v1/papers/" + paperId;
const reviewMessage = document.querySelector("#review-message");
const editor = document.querySelector("#organization");
const category = document.querySelector("#organization-category");
const chips = document.querySelector("#organization-tags");
const newTag = document.querySelector("#new-tag");
const save = document.querySelector("#save-organization");
const message = document.querySelector("#organization-message");
let tags = Array.from(chips.querySelectorAll("[data-name]"), (node) => node.dataset.name);
let currentCategory = category.value;
let tagsChanged = false;
let saving = false;
let timer;
let reviewing = false;
const normalized = (value) => value.normalize("NFKC").trim().replace(/\s+/g, " ").toLocaleLowerCase();

function dirty() {
    return category.value !== currentCategory || tagsChanged;
}

function renderTags() {
    chips.replaceChildren();
    if (!tags.length) {
        const empty = document.createElement("span");
        empty.className = "muted";
        empty.textContent = "暂无标签";
        chips.append(empty);
    }
    for (const name of tags) {
        const chip = document.createElement("span");
        chip.className = "tag-chip";
        chip.textContent = name;
        const button = document.createElement("button");
        button.type = "button";
        button.dataset.removeTag = name;
        button.setAttribute("aria-label", "移除标签 " + name);
        button.textContent = "×";
        chip.append(button);
        chips.append(chip);
    }
}

window.unsavedOrg=()=>dirty()||!!newTag.value;
function syncOrganization(data) {
    editor.dataset.version = String(data.organization_version);
    currentCategory = data.category ? String(data.category.id) : "";
    if (data.category && !Array.from(category.options).some((option) => option.value === currentCategory)) {
        category.add(new Option(data.category.name, currentCategory));
    }
    category.value = currentCategory;
    tags = data.tags.map((tag) => tag.name);
    tagsChanged = false;
    renderTags();
}

function addTag() {
    const name = newTag.value.normalize("NFKC").trim().replace(/\s+/g, " ");
    if (!name) return;
    if (tags.some((tag) => normalized(tag) === normalized(name))) {
        showMessage(message, "该标签已存在。");
        return;
    }
    if (tags.length >= 30) {
        showMessage(message, "每篇论文最多 30 个标签。");
        return;
    }
    tags.push(name);
    tagsChanged = true;
    newTag.value = "";
    showMessage(message);
    renderTags();
}

document.querySelector("#add-tag").addEventListener("click", addTag);
newTag.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.isComposing) {
        event.preventDefault();
        addTag();
    }
});
chips.addEventListener("click", (event) => {
    const button = event.target.closest("[data-remove-tag]");
    if (!button) return;
    tags = tags.filter((tag) => tag !== button.dataset.removeTag);
    tagsChanged = true;
    showMessage(message);
    renderTags();
});

editor.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!dirty() || saving) return;
    saving = true;
    save.disabled = true;
    category.disabled = true;
    newTag.disabled = true;
    document.querySelector("#add-tag").disabled = true;
    for (const button of chips.querySelectorAll("button")) button.disabled = true;
    const body = {expected_version: Number(editor.dataset.version)};
    if (category.value !== currentCategory) body.category_id = category.value ? Number(category.value) : null;
    if (tagsChanged) body.tags = tags.slice();
    showMessage(message);
    try {
        const data = await fetchJSON(api + "/organization", jsonRequest("PATCH", body));
        syncOrganization(data);
        showMessage(message, "分类与标签已保存。");
        parent.refreshLibrary?.();
    } catch (error) {
        showMessage(message, error.message);
        if (error.code === "ORGANIZATION_CHANGED") {
            const link = document.createElement("button");
            link.type = "button";
            link.className = "button secondary";
            link.textContent = "载入最新分类与标签";
            link.addEventListener("click", async () => {
                try {
                    syncOrganization(await fetchJSON(api + "/initial-review"));
                    showMessage(message, "已载入当前保存的分类与标签。");
                } catch (refreshError) {
                    showMessage(message, refreshError.message);
                }
            });
            message.append(" ", link);
        }
    } finally {
        saving = false;
        save.disabled = false;
        category.disabled = true;
        newTag.disabled = false;
        document.querySelector("#add-tag").disabled = false;
        for (const button of chips.querySelectorAll("button")) button.disabled = false;
    }
});

async function refresh() {
    const response = await fetch("/papers/" + paperId + "/initial-review", {cache: "no-store"});
    if (!response.ok) throw new Error("暂时无法读取初筛进度。");
    review.innerHTML = await response.text();
    if (!dirty() && !saving && !newTag.value) {
        const data = await fetchJSON(api + "/initial-review");
        if (!dirty() && !saving && !newTag.value && Number(editor.dataset.version) !== data.organization_version) {
            syncOrganization(data);
        }
    }
}

async function poll() {
    clearTimeout(timer);
    try {
        await refresh();
        showMessage(reviewMessage);
        if (!review.querySelector('[data-review-active="true"]')) return;
    } catch (error) {
        showMessage(reviewMessage, error.message);
    }
    timer = setTimeout(poll, document.hidden ? 5000 : 1500);
}

review.addEventListener("click", async (event) => {
    const button = event.target.closest("[data-start-review], [data-retry-review]");
    if (!button || reviewing) return;
    reviewing = true;
    clearTimeout(timer);
    button.disabled = true;
    try {
        if (button.dataset.retryReview) {
            const options = jsonRequest("POST", {mode: "unfinished"});
            options.headers["Idempotency-Key"] = crypto.randomUUID();
            await fetchJSON("/api/v1/jobs/" + button.dataset.retryReview + "/retry", options);
        } else {
            await fetchJSON(api + "/initial-review", {method: "POST"});
        }
        await poll();
    } catch (error) {
        showMessage(reviewMessage, error.message);
        button.disabled = false;
    } finally {
        reviewing = false;
    }
});

if (review.querySelector('[data-review-active="true"]')) timer = setTimeout(poll, 1500);
