import {$, api, button, click, node, notice, readState, request, storeState, submit} from "./desktop-common.js";
import {setupCollections} from "./desktop-collections.js";
import {renderFilters, setupLibraryControls} from "./workspace-controls.js";
import {setupWorkspaceDetail} from "./desktop-workspace-detail.js";
import {estimate, review} from "./desktop-audit.js";

import {setupResearch,analyze,localFilter,modelFilter} from "./research.js";
const pageSize = 50;

export async function initLibrary(status) {
    const filterKey = "workbench.workspace:" + status.library;
    setupLibraryControls("workbench.columns:" + status.library);
    let filters = {query: "", category: "", tags: [], archived: false, collection: null, texState: "", sort: "newest",
        offset: 0, paper: null, anchor: null, scroll: 0, expanded: [], ...readState(filterKey, {})};
    const chosen = new Set();
    const expanded = new Set(filters.expanded);
    const viewport = $("library-table-wrap");
    let categories = [],researchUI;
    let rows = [];
    let sequence = 0;
    let taskFingerprint;
    let refreshing = false;

    function store() {
        storeState(filterKey, {...filters, expanded: [...expanded]});
    }

    function capturePosition() {
        const visibleTop = viewport.getBoundingClientRect().top;
        const anchor = [...$("library-rows").children].find((row) => row.getBoundingClientRect().bottom > visibleTop);
        filters.anchor = anchor ? Number(anchor.dataset.paper) : null;
        filters.scroll = anchor ? visibleTop - anchor.getBoundingClientRect().top : 0;
        store();
    }

    const collections = setupCollections({
        choose: changeScope, changed: changeScope, selectedPapers: () => [...chosen], expanded, saveExpanded: store,
    });
    const detail = setupWorkspaceDetail({categories: () => categories, collections: collections.items,
        beforeNavigate: capturePosition, organizationSaved: async (id) => {
            await loadTagOptions();
            capturePosition();
            await load({restore: true, changedPaper: id});
        }});

    function syncSelection() {
        const checked = rows.filter((paper) => chosen.has(paper.id)).length;
        $("select-all").checked = checked > 0 && checked === rows.length;
        $("select-all").indeterminate = checked > 0 && checked < rows.length;
        $("select-all").disabled = !rows.length;
        $("batch-count").parentElement.hidden=!chosen.size;
        $("batch-count").textContent = "已选 " + chosen.size + " 篇";
        $("analyze-selected").textContent = "分析已选 " + chosen.size + " 篇";
        for (const id of ["open-exports", "audit-batch", "open-agents", "add-memberships", "remove-memberships"]) {
            $(id).disabled = !chosen.size;
        }
    }

    async function selectPaper(id) {
        filters.paper = id;
        for (const row of $("library-rows").children) {
            const selected = Number(row.dataset.paper) === id;
            row.dataset.selected = String(selected);
            row.querySelector(".paper-link").setAttribute("aria-pressed", String(selected));
        }

        store();
        await detail.show(id);
    }

    function makeRow(paper) {
        const row = node("tr", "", {"data-paper": paper.id, "data-selected": paper.id === filters.paper});
        row.draggable=!filters.archived;
        row.ondragstart=event=>researchUI?.drag.start(event,paper.id);
        row.ondragend=()=>researchUI?.drag.end();
        row.addEventListener("click", (event) => {
            if (!event.target.closest("button,input,a")) selectPaper(paper.id);
        });
        const box = node("input", "", {type: "checkbox", "aria-label": "选择 " + (paper.title || paper.original_name)});
        box.checked = chosen.has(paper.id);
        box.addEventListener("change", () => {
            if (box.checked) chosen.add(paper.id);
            else chosen.delete(paper.id);
            syncSelection();
        });
        const select = node("td");
        select.append(box);
        const description = node("td");
        const link = button(paper.title_zh || paper.title || paper.original_name, () => selectPaper(paper.id),
            {class: "paper-link", "aria-pressed": paper.id === filters.paper});
        description.append(link);
        const links=paper.research.links, core=links.find(item=>item.role==="core");
        const related=links.filter(item=>item.role==="related").length;
        const topic=core?.path.at(-1)||(related?"无核心":paper.category?.name);
        const fullPath=links.map(item=>item.path.join(" › ")).join("\n");
        if(topic)description.append(node("small",topic,{class:"compact-topic",title:fullPath||topic}));
        if (paper.title_zh && paper.title) description.append(node("small", paper.title, {lang: "en"}));
        description.append(node("small", [...paper.authors, paper.year].filter(Boolean).join(" · ")));
        const org = node("td", topic||"未分类",fullPath?{title:fullPath}:{});
        if(paper.research.pending)org.append(node("small"," · 待确认"));
        if(related)org.append(node("small"," · 关联 "+related));
        if(paper.research.mode==="legacy")org.append(node("small"," · 待映射"));
        if (paper.tags.length) {
            const tags = node("div");
            tags.append(...paper.tags.map((tag) => node("span", tag.name, {class: "tag"})));
            org.append(tags);
        }
        const state = node("td");
        state.append(node("span", paper.has_translation ? "有译文" : "无译文", {class: "translation-label","data-ready":String(paper.has_translation)}));
        const review = {processing: "初筛进行中", needs_attention: "初筛待处理", finished: "已初筛", not_started: "待初筛"};
        state.append(node("small", review[paper.review_state], {class: "badge"}));
        if (paper.parse_state === "needs_review") state.append(node("small", "原文待核对", {class: "badge warn"}));
        const actions = node("td");
        const archive = button(filters.archived ? "恢复" : "归档", async () => {
            const archived = !filters.archived;
            archive.disabled = true;
            try {
                await request(api + "/papers/" + paper.id + "/archive", "PATCH", {archived});
                if (archived) {
                    chosen.delete(paper.id);
                    box.checked = false;
                    syncSelection();
                }
                capturePosition();
                await load({restore: true});
            } catch (error) { notice(error.message, true); }
            finally { archive.disabled = false; }
        });
        actions.append(archive);
        row.append(select, description, org, state, actions);
        return row;
    }

    async function load({restore = false, changedPaper = null} = {}) {
        const stamp = ++sequence;
        $("analyze-filter").disabled = true;
        viewport.setAttribute("aria-busy","true");
        const query = new URLSearchParams({q: filters.query, archived: filters.archived, offset: filters.offset,
            limit: pageSize, sort: filters.sort, workspace: true});
        if (filters.research) query.set("research_filter",JSON.stringify(filters.research));
        if (filters.collection) query.set("collection_id", filters.collection);
        if (filters.texState) query.set("tex_state", filters.texState);
        if (restore && filters.anchor) query.set("anchor_id", filters.anchor);
        if (filters.category) query.set("category_id", filters.category);
        const intent = filters.intent;
        for (const tag of filters.tags) query.append("tag_id", tag);
        if (intent?.title) query.set("title", intent.title);
        if (intent?.author) query.set("author", intent.author);
        let result;
        try {
            result = await request(api + "/papers?" + query);
        } catch (error) {
            if (stamp !== sequence) return;
            if (error.code !== "COLLECTION_NOT_FOUND") throw error;
            await collections.refresh();
            if (stamp !== sequence) return;
            notice("原收藏夹已删除，已返回全部文献。");
            return changeScope(null, false);
        } finally {
            if (stamp === sequence) viewport.removeAttribute("aria-busy");
        }
        if (stamp !== sequence) return;
        researchUI?.counts(result.topic_counts);
        $("analyze-filter").disabled = !result.total;
        $("analyze-filter").textContent = "分析全部命中 " + result.total + " 篇";
        renderFilters(filters, researchUI.label, async patch => {
            if (filters.intent && !patch.intent) patch.intent = {...filters.intent, summary:null};
            if (!await applyFilters(patch)) return;
            $("search").value = filters.query;
            $("category").value = filters.category;
            $("translation-filter").value = filters.texState;
            if (patch.tags) await loadTagOptions();
            $("active-filters").querySelector("button")?.focus();
            if ($("active-filters").hidden) $("search").focus();
        });
        filters.offset = result.offset;
        const focusedPaper = document.activeElement?.closest(".paper-link")?.closest("tr")?.dataset.paper;
        rows = result.items;
        $("library-rows").replaceChildren(...rows.map(makeRow));
        const anchor = restore && $("library-rows").querySelector('[data-paper="' + filters.anchor + '"]');
        viewport.scrollTop = 0;
        if (anchor) viewport.scrollTop = anchor.getBoundingClientRect().top - viewport.getBoundingClientRect().top + filters.scroll;
        if (focusedPaper) $("library-rows").querySelector('[data-paper="' + focusedPaper + '"] .paper-link')?.focus({preventScroll: true});
        $("library-count").textContent = "共 " + result.total + " 篇" + (filters.archived ? "已归档文献" : "文献");
        $("empty-state").hidden = Boolean(rows.length);
        $("empty-state").textContent = !$("active-filters").hidden ?
            "没有符合条件的文献。" : filters.archived ? "暂无已归档文献。" :
                filters.collection ? "此收藏夹及其下级暂无文献。" : "文献库为空。可批量导入带文字层的英文 PDF。";
        if (!rows.length && !filters.archived) $("empty-state").append(node("a","导入 PDF",{href:"/import",class:"button primary"}));
        $("prev-list").disabled = filters.offset === 0;
        $("next-list").disabled = filters.offset + pageSize >= result.total;
        $("list-page").textContent = rows.length ? (filters.offset + 1) + "–" + (filters.offset + rows.length) : "0";
        syncSelection();
        const interpretedFields = intent?.summary || [intent?.title && "标题包含 " + intent.title, intent?.author && "作者包含 " + intent.author].filter(Boolean);
        $("agent-filter-summary").hidden = !interpretedFields.length;
        $("agent-filter-summary").textContent = interpretedFields.join(" · ");
        if (filters.paper && !rows.some((row) => row.id === filters.paper)) {
            if (filters.paper === changedPaper) notice("已保存分类与标签。此文献不再匹配当前筛选。");
            filters.paper = null;
            await detail.show(null);
        }
        store();
    }

    async function changeScope(id, archived = false, retain = false) {
        const scopeChanged = filters.collection !== id || filters.archived !== archived;
        if(scopeChanged&&!retain&&chosen.size&&!confirm("切换文献范围将清除勾选，继续吗？"))return;
        if (!scopeChanged || retain) capturePosition();
        else {
            filters = {...filters, collection: id, archived, paper: null, anchor: null, scroll: 0, offset: 0};
            chosen.clear();
            await detail.show(null);
        }
        for (let item = collections.items.get(id); item?.parent_id; item = collections.items.get(item.parent_id)) {
            expanded.add(item.parent_id);
        }
        collections.render(id, archived);
        await load({restore: !scopeChanged || retain});
        if (filters.paper) await detail.show(filters.paper, {quiet: true});
    }

    function togglePane(name, visible) {
        const content = $(name === "detail" ? "workspace-detail" : "collection-pane");
        if(visible && innerWidth<=740)togglePane(name==="detail"?"collections":"detail",false);
        content.hidden = !visible;
        if(name==="detail")researchUI?.remember(visible);
        $("library-workspace").dataset[name] = String(visible);
        $("toggle-" + name).setAttribute("aria-expanded", String(visible));
    }

    const taskStamp = (data) => JSON.stringify([
        data.research_revision, data.task_counts,
        data.active.map((task) => [task.id, task.status]), data.interrupted.map((task) => task.id),
        data.held.map((task) => [task.id, task.status]),
        data.agents.map((task) => [task.id, task.state, task.stage, task.error]),
        (data.tex_tasks || []).map((task) => [task.id, task.state, task.error_code]),
    ]);
    let lastSuccess = new Date(), failures = 0;
    const refreshTasks = async (force = false) => {
        if (refreshing) return;
        refreshing = true;
        try {
            const data = await request("/desktop/api/status?view=library");
            if (data.library !== status.library) throw Error("文献库已切换，操作未执行。");
            parent.dispatchEvent(new CustomEvent("workbench-activity", {detail:data}));
            const fingerprint = taskStamp(data);
            if (force || taskFingerprint !== fingerprint) {
                capturePosition();
                await load({restore: true});
                if (filters.paper) await detail.show(filters.paper, {quiet: true});
                taskFingerprint = fingerprint;
            }
            failures = 0;
            lastSuccess = new Date();
            $("retry-status").hidden = true;
        } catch (error) {
            if (++failures >= 2) {
                $("retry-status").hidden = false;
                $("retry-status").textContent = "状态刷新失败 · 上次更新 " + lastSuccess.toLocaleTimeString() + " · 点击重试";
                parent.dispatchEvent(new CustomEvent("workbench-activity", {detail:null}));
            }
        } finally {
            refreshing = false;
        }
    };

    function selectedTags() {
        return [...$("tag-options").querySelectorAll("input:checked")].map((control) => Number(control.value));
    }

    function syncTagSummary() {
        const names = [...$("tag-options").querySelectorAll("input:checked")].map((control) => control.dataset.name);
        const summary = $("tag-filter-summary");
        summary.textContent = names.length ? "标签 · " + names.length : "全部标签";
        summary.title = names.join("、");
    }

    async function loadTagOptions() {
        const data = await request(api + "/tags");
        const items = new Map(data.items.map((item) => [item.id, item.name]));
        for (const id of filters.tags) if (!items.has(id)) items.set(id, "标签 " + id + "（暂无文献）");
        const options = [...items].map(([id, name]) => {
            const label = node("label", "", {class: "check"});
            const input = node("input", "", {type: "checkbox", value: id, "data-name": name});
            input.checked = filters.tags.includes(id);
            label.append(input, node("span", name));
            return label;
        });
        $("tag-options").replaceChildren(...(options.length ? options : [node("p", "暂无标签", {class: "muted"})]));
        syncTagSummary();
    }

    async function applyFilters(values) {
        if(chosen.size&&!confirm("更改筛选将清除已勾选的 "+chosen.size+" 篇，继续吗？")){
            $("category").value=filters.category;
            $("translation-filter").value=filters.texState;
            $("library-sort").value=filters.sort;
            $("search").value=filters.query;
            await loadTagOptions();
            return;
        }
        chosen.clear();
        filters = {...filters, ...values, paper: null, anchor: null, scroll: 0, offset: 0};
        await detail.show(null);
        await load();
        return true;
    }

    const [categoryData] = await Promise.all([
        request(api + "/categories?include_inactive=true"), loadTagOptions(), collections.refresh(),
    ]);
    categories = categoryData.items;
    $("category").append(...categories.map((item) => node("option", item.name, {value: item.id})));
    $("search").value = filters.query;
    $("category").value = filters.category;
    if ([...$("translation-filter").options].some((option) => option.value === filters.texState)) {
        $("translation-filter").value = filters.texState;
    } else {
        filters = {...filters, texState: "", anchor: null, offset: 0};
        store();
    }
    $("library-sort").value = filters.sort;
    if (filters.collection && !collections.items.has(filters.collection)) {
        filters = {...filters, collection: null, anchor: null, scroll: 0, offset: 0};
        notice("原收藏夹已删除，已返回全部文献。");
    }
    collections.render(filters.collection, filters.archived);
    for (const name of ["collections", "detail"]) click("toggle-" + name,
        () => togglePane(name, $("toggle-" + name).getAttribute("aria-expanded") !== "true"));
    taskFingerprint = taskStamp(status);
    submit($("library-filter"), () => applyFilters({query: $("search").value, intent: null}));
    const updateFilters = async () => {
        syncTagSummary();
        try {
            await applyFilters({category: $("category").value, tags: selectedTags(),
                texState: $("translation-filter").value, sort: $("library-sort").value});
        } catch (error) { notice(error.message, true); }
    };
    for (const id of ["category", "tag-options", "translation-filter", "library-sort"]) {
        $(id).addEventListener("change", updateFilters);
    }
    async function filterIntent(intent){
        if(!intent)return;
        if(!confirm("应用以下本地筛选条件？\n"+intent.summary.join(" / ")))return;
        $("search").value = "";
        $("category").value = intent.category_id || "";
        const loading = applyFilters({query: "", category: $("category").value, tags: intent.tag_ids, research:intent.research, intent});
        await Promise.all([loading, loadTagOptions()]);
        await researchUI.refresh();
    }
    const filterPreview=$("agent-filter-preview"),instruction=$("agent-instruction");
    let filterRevision=0;
    instruction.addEventListener("input",()=>{filterRevision++;filterPreview.hidden=true;filterPreview.replaceChildren()});
    function showFilterIntent(intent){
        filterPreview.hidden=false;
        filterPreview.replaceChildren(node("p",intent.summary.length?"已识别 · "+intent.summary.join(" / "):"待补充筛选条件"));
        for(const clause of intent.unresolved)filterPreview.append(node("p",clause.text+" · "+clause.message));
        if(intent.summary.length)filterPreview.append(button("应用已识别条件",async()=>{
            try{await filterIntent(intent)}catch(error){notice(error.message,true)}
        }));
    }
    async function previewFilter(useModel=false){
        const turn=++filterRevision;
        const parsed=await localFilter(instruction.value.trim());
        if(turn!==filterRevision)return;
        showFilterIntent(parsed);
        if(!useModel||!parsed.unresolved.length)return;
        const proposed=await modelFilter(parsed.unresolved.map(clause=>clause.text).join("、"));
        if(!proposed||turn!==filterRevision)return;
        const merged={...parsed,title:parsed.title||proposed.title,author:parsed.author||proposed.author,
            tag_ids:[...new Set([...parsed.tag_ids,...proposed.tag_ids])],
            research:{...parsed.research,topics:[...new Set([...(parsed.research.topics||[]),...(proposed.research.topics||[])])]},
            summary:[...parsed.summary,...proposed.summary],unresolved:parsed.unresolved};
        showFilterIntent(merged);
    }
    submit($("agent-filter-form"),()=>previewFilter());
    click("rs-parse",()=>previewFilter(true));
    click("prev-list", async () => { filters.offset -= pageSize; await load(); });
    click("next-list", async () => { filters.offset += pageSize; await load(); });
    $("select-all").addEventListener("change", () => {
        for (const row of rows) {
            if ($("select-all").checked) chosen.add(row.id);
            else chosen.delete(row.id);
        }
        for (const row of $("library-rows").children) {
            row.querySelector("input[type=checkbox]").checked = chosen.has(Number(row.dataset.paper));
        }
        syncSelection();
    });

    click("audit-batch", () => review([...chosen]));
    let agentPapers = [];
    const agentDialog = $("agent-dialog");
    click("open-agents", async () => {
        agentPapers = [...chosen];
        $("agent-selection-count").textContent = "启用检索后自动审核 · " + await estimate(agentPapers);
        $("agent-error").textContent = "";
        $("run-retrieval").checked = true;
        $("run-translation").checked = status.model.configured;
        agentDialog.showModal();
    });
    submit($("agent-form"), async () => {
        await request(api + "/agent-tasks", "POST", {paper_ids: agentPapers, retrieval: $("run-retrieval").checked,
            translation: $("run-translation").checked});
        agentDialog.close();
        notice("已提交 " + agentPapers.length + " 篇论文。");
        const link = node("a", "查看后台任务", {href: "/desktop/tasks"});
        link.addEventListener("click", capturePosition);
        $("notice").append(" ", link);
        await refreshTasks().catch(() => {});
    }, (error) => { $("agent-error").textContent = error.message; });

    click("analyze-selected",()=>analyze([...chosen]));
    click("analyze-filter",()=>analyze([],false,{kind:"filter",filters:{
        query:filters.query,category_id:filters.category||null,tag_ids:[...filters.tags],tex_state:filters.texState||null,
        collection_id:filters.collection||null,research:filters.research||{},
        title:filters.intent?.title||"",author:filters.intent?.author||"",archived:filters.archived
    }}));
    const exportDialog = $("selection-dialog");
    let exportPapers = [];
    click("open-exports", async () => {
        exportPapers = [...chosen];
        $("selection-title").textContent="导出所选 "+chosen.size+" 篇文献";
        $("selection-error").textContent = "";
        exportDialog.showModal();
    });
    submit($("selection-form"), async () => {
        const receipt = await request(api + "/exports", "POST", {
            paper_ids: exportPapers,
        });
        exportDialog.close(); notice("已提交导出 #"+receipt.export_id+"，可在导出记录中查看。"); parent.invalidateExports?.();
    }, (error) => { $("selection-error").textContent = error.message; });
    researchUI=await setupResearch(applyFilters,togglePane,()=>filters,id=>{
        const papers=id!==undefined?(chosen.has(id)?[...chosen]:[id]):chosen.size?[...chosen]:filters.paper?[filters.paper]:[];
        const revisions=Object.fromEntries(rows.filter(paper=>papers.includes(paper.id)&&Number.isInteger(paper.research?.rev))
            .map(paper=>[paper.id,paper.research.rev]));
        return {papers,revisions};
    });
    window.filterResearch=async research=>{
        if(!await applyFilters({research,query:"",category:"",tags:[],intent:null,archived:false,collection:null,texState:""}))return;
        $("category").value="";
        $("search").value="";$("translation-filter").value="";collections.render(null,false);await loadTagOptions();
    };
    window.refreshLibrary=async()=>{
        categories=(await request(api+"/categories?include_inactive=true")).items;
        const list=$("category");
        list.replaceChildren(list.options[0],list.options[1],...categories.map(c=>node("option",c.name,{value:c.id})));
        list.value=filters.category;
        await researchUI.refresh();
        await load({restore:true});
        if(filters.paper)await detail.show(filters.paper,{quiet:true});
    };
    await load({restore: true});
    if (filters.paper) await detail.show(filters.paper);
    $("retry-status").onclick = () => refreshTasks(true);
    window.addEventListener("activate", () => refreshTasks(true));
    window.addEventListener("workbench-session", () => window.refreshLibrary().catch(error => notice(error.message, true)));
    window.visibleInterval(() => refreshTasks(), 3500);
}
