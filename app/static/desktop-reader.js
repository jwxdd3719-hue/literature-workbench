import {setupPDF} from "./desktop-pdf.js";
import {$, api, button, click, node, notice, readState, request, storeState} from "./desktop-common.js";
import {translationTaskLabels} from "./desktop-translation.js";
import {review, auditPanel} from "./desktop-audit.js";

const reviewFields = {question: "研究问题", method: "研究方法", results: "主要结果", contribution: "作者主张的贡献"};
const verification = {verified: "DOI 已核验", not_found: "未找到 DOI", unconfirmed: "DOI 待确认",
    failed: "DOI 核验失败", pending: "DOI 待核验", missing: "原文未提供 DOI"};
const jobState = {...translationTaskLabels, succeeded: "已完成",
    skipped: "已跳过", failed: "失败", interrupted: "已中断", partial: "部分完成"};
const activeStates = new Set(["queued", "running", "waiting_retry"]);

function connectOverlay(scroll, overlay, geometry, boxes) {
    overlay.replaceChildren();
    if (!geometry) return;
    const [a, b, c, d, e, f] = geometry.matrix;
    for (const [x1, y1, x2, y2] of boxes) {
        const xs = [x1, x2, x1, x2], ys = [y1, y1, y2, y2];
        const x = xs.map((value, i) => a * value + c * ys[i] + e);
        const y = ys.map((value, i) => b * xs[i] + d * value + f);
        const left = Math.max(0, Math.min(...x)), top = Math.max(0, Math.min(...y));
        const right = Math.min(geometry.width, Math.max(...x)), bottom = Math.min(geometry.height, Math.max(...y));
        if (right <= left || bottom <= top) continue;
        const box = node("div", "", {class: "highlight-box"});
        box.style.left = (100 * left / geometry.width) + "%";
        box.style.top = (100 * top / geometry.height) + "%";
        box.style.width = (100 * (right - left) / geometry.width) + "%";
        box.style.height = (100 * (bottom - top) / geometry.height) + "%";
        overlay.append(box);
    }
    const first = overlay.firstElementChild;
    if (first) scroll.scrollTop = Math.max(0, first.offsetTop - 75);
}

export async function initReader(paperId, status) {
    const path = api + "/papers/" + paperId;
    const key = "workbench.reader." + paperId;
    const fromLink = new URLSearchParams(location.search);
    const saved = readState(key, {});
    const paper = await request(path);
    const section = paper.sections.find((entry) => String(entry.id) === fromLink.get("section"));
    const state = {drawer:""};
    const panel = fromLink.get("panel") || saved.drawer;
    if (["notes", "refs"].includes(panel)) state.drawer = panel;
    let polling = false, noteFingerprint, referenceFingerprint;
    const write = () => storeState(key,state);
    $("reader-title").textContent = paper.title_zh || paper.title || paper.original_name;
    const navigate = await setupPDF(path,fromLink,fromLink.get("page") || section?.page_from || saved.page,connectOverlay);
    $("reader-meta").textContent = [...paper.authors, paper.year].filter(Boolean).join(" · ");
    $("legacy-paper").href = "/papers/" + paperId + "?classic=1#organization";
    function drawer(name) {
        state.drawer = name;
        $("reader-side").hidden = !name;
        $("reader-grid").dataset.drawer = String(Boolean(name));
        $("reader-notes").hidden = name !== "notes";
        $("reader-refs").hidden = name !== "refs";
        $("toggle-notes").setAttribute("aria-expanded", String(name === "notes"));
        $("toggle-refs").setAttribute("aria-expanded", String(name === "refs"));
        write();
    }

    function evidence(point) {
        const item = node("div");
        if (point.page_from) item.append(button("PDF 第 " + point.page_from + " 页", () => navigate(point.page_from, point.locations || [])));
        if (point.page_to && point.page_to !== point.page_from) item.append(
            button("PDF 第 " + point.page_to + " 页", () => navigate(point.page_to, point.locations || [])));
        if (point.quote) item.append(node("blockquote", point.quote, {lang: "en"}));
        return item;
    }

    let editing = false, noteRequest = 0, attemptedRecovery = false;
    async function notes() {
        if (editing) return;
        const seq = ++noteRequest;
        const paper = await request(path);
        if (editing || seq !== noteRequest) return;
        const jobs = paper.initial_review_jobs;
        const summary = jobs.find(job => job.type === "abstract_translate");
        const writing = jobs.find(job => job.type === "reading_notes");
        const canComplete = !paper.note_edits.fields.abstract_zh && !paper.abstract_translation?.text_zh && (!summary || summary.status === "skipped");
        if (!attemptedRecovery && canComplete && paper.notes_authorized && status.model.configured) {
            attemptedRecovery = true;
            try { await request(path + "/initial-review", "POST", {}); }
            catch (error) { notice(error.message, true); }
            return notes();
        }
        const edits = paper.note_edits;
        const current = JSON.stringify([paper.title_zh, paper.author_keywords_zh, paper.abstract, paper.abstract_translation, jobs, paper.reading_notes, edits]);
        if (current === noteFingerprint) return;
        noteFingerprint = current;
        $("reader-title").textContent = paper.title_zh || paper.title || paper.original_name;
        const target = $("reader-notes");
        const entries = [];
        const fields = [
            ["title", "原文标题", paper.title || paper.original_name],
            ["title_zh", "中文标题", paper.title_zh],
            ["keywords", "作者关键词", paper.author_keywords.join("、")],
            ["keywords_zh", "中文关键词", paper.author_keywords_zh.join("、")],
            ["abstract", "作者摘要原文", paper.abstract?.original_text],
            ["abstract_zh", "中文摘要译文", paper.abstract_translation?.text_zh],
            ...Object.entries(reviewFields).map(([key, label]) => [key, label, paper.reading_notes?.items[key]?.text_zh])
        ];
        const toolbar = node("article");
        const active = jobs.some(job => activeStates.has(job.status));
        const label = Object.keys(edits.fields).length ? "阅读笔记 · 已编辑" : paper.reading_notes ? "阅读笔记 · AI 初版" : "阅读笔记";
        toolbar.append(node("h3", label));
        const run = (label, url, body) => button(label, async event => {
            const control = event.currentTarget;
            control.disabled = true;
            try { await request(url, "POST", body); await notes(); }
            catch (error) { notice(error.message, true); }
            finally { control.disabled = false; }
        });
        if (!active && (!writing || canComplete)) {
            if (status.model.configured) toolbar.append(run(writing ? "重新提取并翻译摘要" : "生成笔记和中文摘要", path + "/initial-review", {}));
            else toolbar.append(node("p", "请先在设置中配置主模型。"));
        }
        for (const job of [summary, writing].filter(Boolean)) {
            if (["succeeded", "skipped"].includes(job.status)) continue;
            const row = node("p", job.label + " · " + (jobState[job.status] || job.status) + (job.error ? " · " + job.error.message : ""));
            if (job.can_retry && status.model.configured) row.append(run("重试", api + "/jobs/" + job.job_id + "/retry",
                {mode: job.status === "interrupted" ? "unfinished" : "failed"}));
            toolbar.append(row);
        }
        const inputs = new Map();
        async function closeEdit() {
            editing = false;
            noteFingerprint = null;
            await notes();
        }
        const edit = button("编辑笔记", () => {
            editing = true;
            const save = button("保存修改", async () => {
                const patch = {};
                for (const [key, input] of inputs) {
                    if (input.value !== input.defaultValue) patch[key] = input.value;
                    if (input.dataset.reset) patch[key] = null;
                }
                for (const input of inputs.values()) input.disabled = true;
                save.disabled = true;
                cancel.disabled = true;
                try {
                    if (Object.keys(patch).length) await request(path + "/notes", "PUT", {version: edits.version, fields: patch});
                    await closeEdit();
                } catch (error) { notice(error.message, true); }
                finally { save.disabled = cancel.disabled = false; for (const input of inputs.values()) input.disabled = false; }
            }, {class:"primary"});
            const cancel = button("取消", closeEdit);
            toolbar.replaceChildren(save, cancel);
            fields.forEach(([key, label, original], i) => {
                const input = node("textarea", "", {"aria-label": label, rows:key.startsWith("abstract") ? 8 : 3, maxlength:30000});
                input.style.width = "100%";
                input.defaultValue = edits.fields[key] ?? original ?? "";
                inputs.set(key, input);
                const entry = entries[i + 1];
                entry.replaceChildren(node("h3", label), input);
                if (key in edits.fields) entry.append(button("恢复初版", () => {
                    input.value = original ?? "";
                    input.dataset.reset = "1";
                }));
                input.oninput = () => delete input.dataset.reset;
            });
        });
        toolbar.append(edit);
        entries.push(toolbar);
        for (const [key, label, original] of fields) {
            const item = node("article");
            const text = edits.fields[key] ?? original;
            const empty = key === "abstract" ? "尚未从 PDF 中提取到摘要。" :
                key === "abstract_zh" && activeStates.has(summary?.status) ? "正在翻译摘要…" : "暂无内容";
            const content = node("p", text || empty);
            content.style.whiteSpace = "pre-wrap";
            item.append(node("h3", label), content);
            const quotes = paper.reading_notes?.items[key]?.evidence;
            if (quotes?.length && !(key in edits.fields)) {
                const source = node("details");
                source.append(node("summary", "原文出处"), ...quotes.map(evidence));
                item.append(source);
            }
            entries.push(item);
        }
        target.replaceChildren(...entries);
    }

    async function references() {
        const data = await request(path + "/references");
        const current = JSON.stringify(data);
        if (current === referenceFingerprint) return;
        referenceFingerprint = current;
        const target = $("reader-refs");
        const header = node("article");
        header.append(node("h3", "参考文献 · "+data.references.length+" 条"));
        if (data.doi_url) header.append(node("a", "当前论文 DOI", {href: data.doi_url, target: "_blank", rel: "noopener noreferrer"}));
        else if (data.doi_state) header.append(node("p", "当前论文 · " + verification[data.doi_state], {class: "badge"}));
        if (data.scholar_url) header.append(node("a", "在 Google 学术查看", {href: data.scholar_url, target: "_blank", rel: "noopener noreferrer"}));
        header.append(button("查参考文献和 DOI", async () => {
            try {
                await review([paperId], true);
            } catch (error) { notice(error.message, true); }
        }));
        if (data.doi_job && ["partial", "failed", "interrupted"].includes(data.doi_job.status)) {
            header.append(button("继续 DOI 核验", async () => {
                try {
                    await request(api + "/jobs/" + data.doi_job.job_id + "/retry", "POST",
                        {mode: data.doi_job.status === "interrupted" ? "unfinished" : "failed"});
                    await references();
                } catch (error) { notice(error.message, true); }
            }));
        } else if (data.doi_job && activeStates.has(data.doi_job.status)) header.append(node("p", "正在核验 DOI。", {class: "muted"}));
        auditPanel(header, paperId, data.audit, references, navigate);
        const rows = data.references.map((reference) => {
            const item = node("article", "", {class:"reference-entry"});
            const citation = node("p", "", {lang: "en"});
            for (const part of reference.citation_parts) {
                citation.append(part.href
                    ? node("a", part.text, {href: part.href, target: "_blank", rel: "noopener noreferrer"})
                    : part.text);
            }
            item.append(citation);
            if (reference.aliases) item.append(node("small","合并来源 · " + reference.aliases.map(a =>
                a.bibliography_source + " " + (a.original_number || a.ordinal)).join("、")));
            const label = verification[reference.doi_state] || "DOI 状态待核对";
            item.append(node("p", label + (reference.doi_source === "datacite_arxiv" ? " · DataCite" : "") +
                (reference.bibliography_source === "crossref" ? " · Crossref 存交书目" : " · 原 PDF") +
                (reference.parse_state === "needs_review" ? " · 引文解析待核对" : ""), {class: "badge"}));
            if (reference.doi_url) item.append(node("a", "打开 DOI", {href: reference.doi_url, target: "_blank", rel: "noopener noreferrer"}));
            if (reference.scholar_url) item.append(node("a", "在 Google 学术查看", {href: reference.scholar_url, target: "_blank", rel: "noopener noreferrer"}));
            if (reference.target_paper_id) item.append(node("a", "打开被引论文", {href: "/desktop/papers/" + reference.target_paper_id,
                title: reference.target_title || "库内被引论文"}));
            if (reference.match_state === "ambiguous") item.append(node("small", "库内有多个候选版本"));
            for (const page of new Set(reference.locations?.map((point) => point.page) || [])) {
                item.append(button("PDF 第 " + page + " 页", () => navigate(page, reference.locations)));
            }
            return item;
        });
        if (!rows.length) header.append(node("p", "未提取到参考文献。", {class: "muted"}));
        target.replaceChildren(header, ...rows);
    }

    for (const [id, action] of [["toggle-notes", notes], ["toggle-refs", references]]) {
        const name = id === "toggle-notes" ? "notes" : "refs";
        click(id, async () => {
            drawer(state.drawer === name ? "" : name);
            if (state.drawer) await action();
        });
    }
    window.locate=navigate;
    if(parent.pendingLocation?.id===paperId){
        const {page,places}=parent.pendingLocation;
        parent.pendingLocation=null;
        await navigate(page,places);
    }
    window.openPanel=name=>{drawer(name);return name==="refs"?references():notes()};
    drawer(state.drawer);
    if (state.drawer === "notes") await notes();
    if (state.drawer === "refs") await references();
    window.visibleInterval(async () => {
        if (document.hidden || polling || !state.drawer) return;
        polling = true;
        try {
            if (state.drawer === "notes") await notes();
            if (state.drawer === "refs") await references();
        } catch {}
        finally { polling = false; }
    }, 2200);
}
