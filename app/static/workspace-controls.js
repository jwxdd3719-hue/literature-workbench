import {$, button, notice, readState, storeState} from "./desktop-common.js";

export function setupLibraryControls(key) {
    const workspace = $("library-workspace");
    const handle = $("tree-resize");
    const pane = $("collection-pane");
    const saved = readState(key, {});
    const resize = (value, commit = false) => {
        const max = Math.min(360, Math.floor(innerWidth * .26));
        const width = Math.max(150, Math.min(max, value));
        if (innerWidth > 740) workspace.style.setProperty("--tree-width", width + "px");
        handle.setAttribute("aria-valuenow", width);
        handle.setAttribute("aria-valuemin", 150);
        handle.setAttribute("aria-valuemax", max);
        if (commit) {
            saved.width = width;
            storeState(key, saved);
        }
    };
    handle.onpointerdown = event => handle.setPointerCapture(event.pointerId);
    handle.onpointermove = event => {
        if (handle.hasPointerCapture(event.pointerId)) resize(event.clientX - pane.getBoundingClientRect().left);
    };
    handle.onpointerup = () => resize(pane.offsetWidth, true);
    handle.onkeydown = event => {
        if (["ArrowLeft", "ArrowRight"].includes(event.key)) {
            event.preventDefault();
            resize(pane.offsetWidth + (event.key === "ArrowLeft" ? -12 : 12), true);
        }
    };
    const restore = () => resize(saved.width || (innerWidth <= 1080 ? 166 : 206));
    handle.ondblclick = () => {delete saved.width; storeState(key, saved); restore()};
    window.addEventListener("resize", restore);
    restore();
    const model = $("library-model");
    document.addEventListener("pointerdown", event => {
        if (!model.contains(event.target)) model.open = false;
    });
    model.onkeydown = event => {
        if (event.key === "Escape" && model.open) {
            model.open = false;
            model.querySelector("summary").focus();
        }
    };
    const toggle = $("more-filters");
    toggle.onclick = () => toggle.setAttribute("aria-expanded", toggle.getAttribute("aria-expanded") !== "true");
}

export function renderFilters(filters, label, remove) {
    const box = $("active-filters");
    box.replaceChildren();
    function add(text, patch) {
        box.append(button(text + " ×", async () => {
            try { await remove(patch); }
            catch (error) { notice(error.message, true); }
        }, {"aria-label":"移除筛选 " + text}));
    }
    if (filters.query) add("关键词 " + filters.query, {query:""});
    if (filters.category) add("分类 " + $("category").selectedOptions[0]?.textContent, {category:""});
    if (filters.texState) add($("translation-filter").selectedOptions[0].textContent, {texState:""});
    for (const id of filters.tags) {
        const name = [...$("tag-options").querySelectorAll("input")].find(item => Number(item.value) === id)?.dataset.name;
        add("标签 " + (name || id), {tags:filters.tags.filter(key => key !== id)});
    }
    const r = filters.research || {};
    const part = (title, change) => add(title, {research:{...r, ...change}});
    if (r.from) part("自 " + r.from + " 年", {from:""});
    if (r.to) part("至 " + r.to + " 年", {to:""});
    if (r.mode) part(r.mode === "pending" ? "待确认" : r.mode, {mode:""});
    for (const key of ["topics", "terms"]) {
        for (const id of r[key] || []) part(label(id), {[key]:r[key].filter(t => t !== id)});
    }
    for (const [key, values] of Object.entries(r.facets || {})) {
        const facets = {...r.facets};
        delete facets[key];
        part(values.join("、"), {facets});
    }
    for (const key of ["title", "author"]) {
        if (filters.intent?.[key]) add((key === "title" ? "标题 " : "作者 ") + filters.intent[key],
            {intent:{...filters.intent,[key]:"",summary:null}});
    }
    box.hidden = !box.childElementCount;
}
