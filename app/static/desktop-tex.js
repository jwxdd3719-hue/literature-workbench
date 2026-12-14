import {reviewPanel} from "./whole-review.js";
import {renderUsage} from "./tex-usage.js";
import {quoteText} from "./translation-actions.js";
import {api, node, button, request} from "./desktop-common.js";

const active = new Set(["queued", "running", "pausing", "compiling", "reviewing"]);
export const texStages = {not_started: "未生成 TeX", preview: "等待开始", queued: "已排队", running: "处理中", pausing: "正在暂停",
    paused: "已暂停", attention: "需要处理", compiled: "已编译", published: "已发布",
    needs_rebind: "待重新绑定", compiling: "正在编译", reviewing: "正在审查"};
const statusNames = {pending: "需补译", missing: "需补译", failed: "译文待补齐", ready: "已保存",
    translated: "已保存", reused: "已复用", edited: "已校订", protected: "保留原文", original: "保留原文",
    skipped: "保留原文", unchanged: "保留原文", review: "待校核"};
const kindNames = {heading: "标题", paragraph: "正文", body: "正文", abstract: "摘要", title: "题名", table: "表格", gap: "文字层缺失",
    table_caption: "表题", figure: "图片", figure_caption: "图题", caption: "图表题", equation: "公式",
    formula: "公式", bibliography: "参考文献", reference: "参考文献", references: "参考文献", footnote: "脚注",
    table_row: "表格行", table_cell: "表格单元格", panel_label: "子图编号", note: "说明"};
const artifactNames = {pdf: "下载中文 PDF", source: "下载完整 TeX 源码 ZIP"};
export const operationNames = {understanding:"正在理解论文与整理术语",final_review:"正在整合全文与终审",translation: "按原文章节翻译", retry: "补译所选范围", review: "审查", compile: "正在生成中文 PDF", publish: "发布中文 PDF"};
const origins = {manual: "人工校订", restored: "从历史恢复", legacy_edit: "复用旧版人工校订",
    legacy_translation: "复用旧版译文", translation: "首次翻译", retry: "范围补译", model: "模型译文"};

export function hasActiveTex(status) {
    return (status.tex_tasks || []).some((task) => active.has(task.state));
}

function field(text, control) {
    const label = node("label", text);
    label.append(control);
    return label;
}

function versionKey(connection) {
    return connection.connection_id + ":" + connection.version;
}

function bindingPicker(title, connections, selected, changed = () => {}) {
    const group = node("fieldset");
    const connection = node("select", "", {"aria-label": title + "连接"});
    const model = node("select", "", {"aria-label": title + "模型"});
    const refreshModels = (preferred) => {
        const entry = connections.find((item) => versionKey(item) === connection.value);
        model.replaceChildren(...(entry?.models || []).map((name) => node("option", name, {value: name})));
        if (preferred && [...model.options].some((option) => option.value === preferred)) model.value = preferred;
        model.disabled = !model.options.length || !entry?.has_key;
    };
    const choose = (binding) => {
        if (binding) {
            const valid = connections.some(item => versionKey(item) === versionKey(binding)
                && item.has_key && item.models.includes(binding.model));
            connection.value = valid ? versionKey(binding) : "";
        }
        refreshModels(binding?.model);
    };
    const get = () => {
        const entry = connections.find((item) => versionKey(item) === connection.value);
        return entry?.has_key && model.value ? {connection_id: entry.connection_id, version: entry.version, model: model.value} : null;
    };
    for (const entry of connections) {
        const label = entry.name + " · 版本 " + entry.version + (entry.has_key ? "" : "（缺少凭据）");
        const option = node("option", label, {value: versionKey(entry)});
        option.disabled = !entry.has_key;
        connection.append(option);
    }
    const available = connections.find((entry) => entry.has_key && entry.is_default) || connections.find((entry) => entry.has_key);
    if (available) connection.value = versionKey(available);
    else connection.disabled = true;
    choose(selected);
    connection.addEventListener("change", () => { refreshModels(); changed(); });
    model.addEventListener("change", changed);
    const fields = node("div", "", {class: "tex-fields"});
    fields.append(field("连接及版本", connection), field("模型", model));
    group.append(node("legend", title), fields);
    return {element: group, get, choose};
}

function moneyInput(value, label) {
    return node("input", "", {type: "number", value: value ?? "", min: 0, step: "any", "aria-label": label});
}

function budgetFields(task) {
    const element = node("div", "", {class: "tex-fields"});
    const rates = {
        input_rate: ["输入费率（元／百万 token）", moneyInput(task.input_rate, "输入费率")],
        output_rate: ["输出费率（元／百万 token）", moneyInput(task.output_rate, "输出费率")],
    };
    element.append(...Object.values(rates).map(([label, control]) => field(label, control)));
    return {element, get: () => Object.fromEntries(Object.entries(rates).map(([key, [, control]]) =>
        [key, control.value === "" ? null : control.valueAsNumber]))};
}

function itemText(item) {
    return item.source ?? item.original_text ?? item.text ?? "";
}

function itemLocations(item) {
    return item.locations || [];
}

function itemPage(item) {
    return item?.page_from || item?.page || itemLocations(item || {})[0]?.page || null;
}

function saved(item) {
    return Boolean(item.tex || ["reused", "ready", "translated", "edited"].includes(item.status));
}

function requiresTranslation(item) {
    return item.translate ?? item.translatable ?? !["original", "protected", "skipped", "unchanged"].includes(item.status);
}

function canSelect(item) {
    return requiresTranslation(item) || ["formula", "equation", "table"].includes(item.kind);
}

function canEdit(item) {
    return requiresTranslation(item) || ["formula", "equation"].includes(item.kind);
}

function currentTeX(item) {
    return item.tex || item.generated_tex || "";
}

export function setupTex(paperId, knownConnections, navigate) {
    const url = api + "/papers/" + paperId + "/tex";
    const dialog = document.getElementById("tex-dialog");
    const $ = id => dialog.querySelector("#" + id);
    const feedback = $("tex-feedback");
    const filter = $("tex-filter");
    const selection = new Set();
    const expanded = new Set();
    let task, settingsKey, rowKey, issueKey, usageKey, edit, generation = 0;
    let requestPending = false, poll = false, settingsRefresh = false;
    let connections = knownConnections;

    function originalLink(item, explicitPage) {
        const page = explicitPage || itemPage(item);
        if (!page) return node("span", "原页未知", {class: "muted"});
        const last = item?.page_to;
        const label = "原 PDF 第 " + page + (last && last !== page ? "–" + last : "") + " 页";
        return button(label, () => {
            if (window.unsavedTex?.() && !confirm("放弃尚未保存的校订并定位原文？")) return;
            dialog.close();
            navigate(page, itemLocations(item || {}));
        });
    }

    async function action(name, fields = {}) {
        if (requestPending) return false;
        requestPending = true;
        generation += 1;
        feedback.textContent = "";
        dialog.setAttribute("aria-busy", "true");
        try {
            const body = {action:name,...fields};
            if (["start","resume","repair_stage","skip_stage","sample","fill","retry"].includes(name)) body.cost_limit = null;
            if (["start","resume","repair_stage","skip_stage","sample","fill","retry","review","discard"].includes(name)) {
                if (window.unsavedTex?.()) throw new Error("请先保存当前校订。");
                if ($("tex-retain").checked && !["review","discard"].includes(name)) {
                    body.retain_once=true;
                    $("tex-retain").checked=false;
                }
                const q = await request(url+"/quote","POST",body);
                const title = {repair_stage:"仅重试本轮失败段，完成后暂停",skip_stage:"只发未发送章节，局部异常保留待修复，完成后暂停",start:"生成译文",resume:"继续未完成范围",sample:"仅补译首批，完成后等待确认",
                    fill:"仅补齐缺失译文",review:"审查所选范围",retry:"重译所选范围，替换当前段落并保留历史修订",
                    discard:"放弃本轮全部暂存译文？原阅读版本不变。"}[name];
                if (!dialog.open || !dialog.isConnected || !confirm(title+"\n"+quoteText(q)+(body.retain_once?"\n仅本次加密留存失败候选。":""))) return false;
                if (["sample", "fill"].includes(name) && q.models.length) {
                    body.binding = q.models[0];
                    body.ids = q.ids;
                }
                body.quote = q.quote;
            }
            accept(await request(url, "PATCH", body));
            return true;
        } catch (error) {
            feedback.textContent = error.message;
            return false;
        } finally {
            requestPending = false;
            dialog.removeAttribute("aria-busy");
        }
    }

    function rawBindingLabel(binding) {
        if (!binding) return "未选择";
        const entry = connections.find((item) => versionKey(item) === versionKey(binding));
        const details = task?.binding_details && Object.values(task.binding_details).find((item) => item &&
            versionKey(item) === versionKey(binding) && item.model === binding.model);
        return [details?.name || entry?.name || binding.connection_id, "版本 " + binding.version, binding.model,
            details?.base_url || entry?.base_url].filter(Boolean).join(" · ");
    }

    function feedbackAtSelection() {
        const retryIds = selectedTranslations();
        $("tex-selection").textContent = "已选 " + selection.size + " 项" +
            (selection.size === retryIds.length ? "" : "（可补译 " + retryIds.length + " 段）");
        if (!task) return;
        $("tex-retry")?.toggleAttribute("disabled", !retryIds.length);
    }

    function selectedTranslations() {
        return (task?.items || []).filter((item) => selection.has(item.id) && requiresTranslation(item)).map((item) => item.id);
    }

    function findBinding(picker) {
        const binding = picker.get();
        if (!binding) feedback.textContent = "请选择已有可用凭据的连接和模型。";
        return binding;
    }

    function settings() {
        const wrap = $("tex-settings");
        wrap.replaceChildren();
        if (!connections.some((entry) => entry.has_key) && (task.can_start || task.needs_rebind.length)) {
            wrap.append(node("a", "在桌面设置中管理模型连接", {href: "/desktop/settings"}));
        }
        if ((task.can_start ?? task.state === "preview") && !active.has(task.state)) {
            let reviewChanged = false;
            const picks = node("div", "", {class: "tex-fields"});
            const translation = bindingPicker("翻译", connections, task.translation, () => {
                if (!reviewChanged) review.choose(translation.get());
            });
            const review = bindingPicker("审查", connections, task.review || translation.get(), () => { reviewChanged = true; });
            picks.append(translation.element, review.element);
            const form = node("form");
            const budget = budgetFields(task);
            form.append(picks, budget.element, node("button", "开始翻译", {class: "primary", type: "submit"}));
            form.addEventListener("submit", (event) => {
                event.preventDefault();
                const translationBinding = findBinding(translation);
                const reviewBinding = findBinding(review);
                if (!translationBinding || !reviewBinding) return;
                action("start", {translation: translationBinding, review: reviewBinding, ...budget.get()});
            });
            wrap.append(form);
            return;
        }
        wrap.append(node("p", "翻译 " + rawBindingLabel(task.translation)), node("p", "审查 " + rawBindingLabel(task.review)));
        const needed = Array.isArray(task.needs_rebind) ? task.needs_rebind :
            ["translation", "review"].filter((phase) => task.needs_rebind?.[phase]);
        for (const phase of needed) {
            const title = phase === "translation" ? "翻译" : "审查";
            const replacement = bindingPicker("重新绑定" + title, connections, task[phase]);
            replacement.element.append(button("保存" + title + "绑定", () => {
                const binding = findBinding(replacement);
                if (binding) action("rebind", {phase, binding});
            }));
            wrap.append(replacement.element);
        }
        if (active.has(task.state)) return;
        for (const operation of task.unavailable_operations || []) {
            const review = operation.kind === "review";
            const title = (review ? "审查" : "补译") + " · " + operation.ids.length + " 项";
            const replacement = bindingPicker("重新绑定该范围 · " + title, connections, operation.binding);
            replacement.element.append(node("p", rawBindingLabel(operation.binding)), button("保存该范围的新绑定", () => {
                const binding = findBinding(replacement);
                if (binding) action("rebind",{operation_id:operation.id,binding});
            }));
            wrap.append(replacement.element);
        }
        const rateDetails = node("details");
        const rateForm = node("form");
        const budget = budgetFields(task);
        rateForm.append(budget.element, node("button", "保存费率", {type: "submit"}));
        rateForm.addEventListener("submit", (event) => { event.preventDefault(); action("budget", budget.get()); });
        rateDetails.append(node("summary", "费率与用量估算"), rateForm);
        if (task.regenerating) { rateDetails.open=task.error?.code==="TEX_COST_LIMIT"; wrap.append(rateDetails); return; }
        if (task.error?.code === "TEX_COST_LIMIT") rateDetails.open = true;
        const scoped = node("details");
        scoped.append(node("summary", "补译和审查范围"));
        const change = node("input", "", {type: "checkbox"});
        const replacement = bindingPicker("本次请求", connections, task.translation);
        const retry = button("重新翻译所选段落", () => {
            const binding = change.checked ? findBinding(replacement) : null;
            if (change.checked && !binding) return;
            action("retry", {ids: selectedTranslations(), ...(binding ? {binding} : {})});
        }, {id: "tex-retry"});
        retry.disabled = !selectedTranslations().length;
        replacement.element.hidden = true;
        change.addEventListener("change", () => { replacement.element.hidden = !change.checked; });
        function review(deep) {
            if (change.checked && !selection.size) {
                feedback.textContent = "请选择要使用替代模型的段落。";
                return;
            }
            const binding = change.checked ? findBinding(replacement) : null;
            if (change.checked && !binding) return;
            action("review", {deep, ...(selection.size ? {ids: [...selection]} : {}), ...(binding ? {binding} : {})});
        }
        const actions = node("div", "", {class: "actions"});
        const advanced=node("details");
        advanced.append(node("summary","高级审查 · 可能多次调用"),button("审查疑点", () => review(false)), button("按章逐段深度审查", () => review(true)));
        actions.append(retry,advanced);
        const override = field("仅为本次所选范围更换连接或模型", change);
        override.className = "check";
        scoped.append(node("p", "选择要补译或审查的段落。审查时清空选择可处理全文对应范围。"),
            override, replacement.element, actions);
        wrap.append(rateDetails, scoped);
    }

    function showEditor(item, section) {
        if(window.unsavedTex?.()&&!confirm("放弃尚未保存的校订？"))return;
        edit = {id: item.id, revision: item.stage?.revision ?? item.revision ?? 0, operation:item.stage?.operation, original:item.stage ? item.stage.tex || "" : currentTeX(item)};
        window.unsavedTex=()=>Boolean(edit&&edit.original!==$("tex-editor-input").value);
        $("tex-editor-source").textContent = itemText(item);
        $("tex-editor-input").value = edit.original;
        $("tex-history").hidden = Boolean(item.stage);
        if (item.stage) $("tex-editor-source").textContent = item.prompt_source || itemText(item);
        $("tex-history").open = false;
        $("tex-history-rows").replaceChildren();
        const editor = $("tex-editor");
        section.after(editor);
        editor.hidden = false;
        $("tex-editor-input").focus();
    }

    function closeEditor() {
        edit = null;
        const editor = $("tex-editor");
        editor.hidden = true;
        $("tex-usage").before(editor);
    }

    $("tex-editor-cancel").addEventListener("click", ()=>{if(!window.unsavedTex?.()||confirm("放弃尚未保存的校订？"))closeEditor()});
    $("tex-history").addEventListener("toggle", async (event) => {
        if (!event.currentTarget.open || !edit) return;
        const selected = edit;
        const wrap = $("tex-history-rows");
        try {
            const history = await request(url + "/history/" + encodeURIComponent(selected.id));
            if (selected !== edit) return;
            wrap.replaceChildren(...(history.items || history).map((version) => {
                const entry = node("article");
                const title = ["版本 " + version.revision, origins[version.origin] || version.origin, version.created_at].filter(Boolean);
                entry.append(node("p", title.join(" · ")), node("pre", version.tex, {class: "tex-fragment"}));
                if (version.revision !== selected.revision) entry.append(button("恢复该版本", async () => {
                    if (await action("restore", {ids: [selected.id], revision: selected.revision, restore_revision: version.revision})) closeEditor();
                }));
                return entry;
            }));
            if (!wrap.children.length) wrap.append(node("p", "尚无校订记录。"));
        } catch (error) { if (selected === edit) wrap.textContent = error.message; }
    });
    $("tex-editor-form").addEventListener("submit", async (event) => {
        event.preventDefault();
        if (!edit) return;
        const fields = {ids: [edit.id], revision: edit.revision, tex: $("tex-editor-input").value};
        if (edit.operation) fields.operation_id = edit.operation;
        if (await action(edit.operation ? "edit_stage" : "edit", fields)) closeEditor();
    });

    function itemArticle(item) {
        const article = node("article");
        const head = node("div", "", {class: "tex-heading"});
        const selectionBox = node("input", "", {type: "checkbox"});
        selectionBox.disabled = !canSelect(item);
        selectionBox.checked = selection.has(item.id);
        selectionBox.addEventListener("change", () => {
            if (selectionBox.checked) selection.add(item.id);
            else selection.delete(item.id);
            feedbackAtSelection();
        });
        const status = item.stage ? "旧版 "+(statusNames[item.status]||item.status) : item.status || (requiresTranslation(item) ? "pending" : "protected");
        const label = field([kindNames[item.kind] || item.kind, statusNames[status] || status].filter(Boolean).join(" · "), selectionBox);
        label.className = "check";
        head.append(label, originalLink(item));
        if (item.stage) {
            const reason = {COPY:"英文照抄",MARKER:"保护标记不符",NO_CHINESE:"缺少中文",MISSING:"缺段",NUMBER:"数字不符",
                REPEAT:"重复长句",SHORT:"译文过短",ORDER:"顺序异常",DUPLICATE:"重复 ID",CITATION:"引用变化",TEX:"TeX 不合法"};
            const state = {failed:"待修复",saved:"已暂存",unsent:"尚未发送"}[item.stage.state];
            head.append(node("strong","本轮"+state+" "+item.stage.reasons.map(k=>reason[k]||k).join("、")));
            if (!active.has(task.state)) head.append(button("校订本轮译文",()=>showEditor(item,article)));
        }
        if (!task.can_start && !task.regenerating && !active.has(task.state) && requiresTranslation(item))
            head.append(button("仅重译此段",()=>action("retry",{ids:[item.id]})));
        if (!task.regenerating && !active.has(task.state) && canEdit(item) && (currentTeX(item) || task.state !== "preview")) {
            head.append(button("校订 TeX", () => showEditor(item, article)));
        }
        article.append(head, node("p", itemText(item), {class: "tex-original", lang: "en"}));
        if (item.stage?.tex) article.append(node("pre",item.stage.tex,{class:"tex-fragment"}));
        if (currentTeX(item)) {
            const tex = node("details");
            tex.append(node("summary", item.stage ? "旧版 TeX" : item.tex ? "已保存 TeX" : "原文结构 TeX"), node("pre", currentTeX(item), {class: "tex-fragment"}));
            article.append(tex);
        }
        return article;
    }

    function rows() {
        const wrap = $("tex-rows");
        if (edit) $("tex-usage").before($("tex-editor"));
        wrap.replaceChildren();
        const unresolved = new Set(task.issues.filter((issue) => !issue.confirmed).map((issue) => issue.item_id));
        const filtered = task.items.filter((item) => {
            if (item.stage && filter.value === "issues") return item.stage.state==="failed";
            if (item.stage && filter.value === "missing") return !item.stage.tex;
            if (item.stage && filter.value === "saved") return Boolean(item.stage.tex);
            if (filter.value === "missing") return requiresTranslation(item) && !saved(item);
            if (filter.value === "saved") return saved(item);
            if (filter.value === "issues") return unresolved.has(item.id);
            return true;
        });
        const sectionList = new Map(task.sections.map((section) => [String(section.ordinal ?? section.id), section]));
        const groups = [];
        for (const item of filtered) {
            const key = String(item.subsection || item.chapter || item.section_id || "");
            if (groups.at(-1)?.key !== key) groups.push({key, items: []});
            groups.at(-1).items.push(item);
        }
        for (const [index, group] of groups.entries()) {
            const {key, items} = group;
            const id = key + ":" + index;
            const section = sectionList.get(key);
            const wrapper = node("details", "", {class: "tex-section"});
            const page = section?.page_from || itemPage(items[0]);
            const reusable = items.filter(i=>i.stage ? i.stage.tex : saved(i)).length;
            const count = items.filter((item) => item.stage ? !item.stage.tex : requiresTranslation(item) && !saved(item)).length;
            const stats = [items.length + " 项", reusable + " 项已保存", count + " 项需补译"];
            if (page) stats.unshift("原 PDF 第 " + page + " 页起");
            let displayed = false;
            const show = () => {
                if (displayed) return;
                displayed = true;
                const scope = items.filter(canSelect).map((item) => item.id);
                const selectGroup = (value) => {
                    for (const item of scope) value ? selection.add(item) : selection.delete(item);
                    for (const [index, article] of [...wrapper.querySelectorAll("article")].entries()) {
                        article.querySelector("input").checked = selection.has(items[index].id);
                    }
                    feedbackAtSelection();
                };
                const actions = node("div", "", {class: "actions"});
                actions.append(button("选中本节显示范围", () => selectGroup(true)), button("清空本节选择", () => selectGroup(false)));
                const targets = items.filter(requiresTranslation).filter(i=>!i.protected_edit).map(i=>i.id);
                if (targets.length && !task.can_start && !task.regenerating && !active.has(task.state))
                    actions.append(button("重译本节显示范围（保留校订）",()=>action("retry",{ids:targets})));
                wrapper.append(actions, ...items.map(itemArticle));
            };
            wrapper.addEventListener("toggle", () => {
                if (wrapper.open) { expanded.add(id); show(); }
                else expanded.delete(id);
            });
            const sectionTitle = section?.title || items[0].section_title || "篇首与其他内容";
            const parent = section?.parent && sectionList.get(String(section.parent));
            const title = parent ? parent.title + " / " + sectionTitle : sectionTitle;
            wrapper.append(node("summary", title + " · " + stats.join(" · ")));
            if (expanded.has(id) || (!expanded.size && index === 0)) { wrapper.open = true; show(); }
            wrap.append(wrapper);
        }
        if (!filtered.length) wrap.append(node("p", "该范围没有原文段落。"));
        feedbackAtSelection();
    }

    function issues() {
        const unresolved = task.issues.filter((issue) => !issue.confirmed);
        $("tex-issues").hidden = !unresolved.length;
        const items = new Map(task.items.map((item) => [item.id, item]));
        $("tex-issue-rows").replaceChildren(...unresolved.map((issue) => {
            const item = items.get(issue.item_id);
            const article = node("article");
            article.append(node("p", issue.message || issue.code));
            const actions = node("div", "", {class: "actions"});
            actions.append(originalLink(item, issue.page));
            if (!task.regenerating && !active.has(task.state)) {
                if (item && canEdit(item)) actions.append(button("校订 TeX", () => showEditor(item, article)));
                if (issue.confirmable !== false) actions.append(button("确认疑点", () => action("confirm", {issue_id: issue.id})));
            }
            if (item) {
                const evidence = node("details");
                evidence.append(node("summary", "对照原文与 TeX"), node("p", itemText(item), {lang: "en"}),
                    node("pre", currentTeX(item) || "尚无已保存片段", {class: "tex-fragment"}));
                article.append(evidence);
            }
            article.append(actions);
            return article;
        }));
    }

    const showReview=reviewPanel($("whole-panel"),url,action,originalLink);
    function accept(next) {
        task = {...next, items: next.items || [], sections: next.sections || [], issues: next.issues || []};
        showReview(task);
        if (!active.has(task.state)) window.dispatchEvent(new Event("activate"));
        const subjects = task.items.filter(requiresTranslation);
        const missing = subjects.filter((item) => !saved(item)).length;
        const doubts = task.issues.filter((issue) => !issue.confirmed).length;
        $("tex-progress").textContent = [task.activity,texStages[task.state] || task.state, task.regenerating && task.stage==="retry" ? "正在暂存新版" : operationNames[task.stage],
            task.regenerating ? "全文重译 " + task.regenerating.done + " / " + task.regenerating.total :
                "翻译进度 " + (subjects.length - missing) + " / " + subjects.length,
            task.reference_count ? task.reference_count + " 条参考文献保留原文" + (task.references_updated ? "（下次编译更新）" : "") : null,
            "语义准确性待核验",
            task.regenerating ? "已暂存 "+task.regenerating.done+" / 待修复 "+task.failed_count+" / 尚未发送 "+task.unsent_count : "剩余 "+(task.regenerating ? task.regenerating.total-task.regenerating.done : missing)+" 段，失败 "+task.failed_count+" 段",
            missing && !task.regenerating ? "尚未完成成品检查" : task.quality, task.published ? "已有正式版" : "尚未发布",
            doubts + " 项待确认疑点", task.error?.message || task.error].filter(Boolean).join(" · ");
        const latest = $("tex-saved-batch");
        latest.replaceChildren();
        if (task.regenerating) latest.append(node("p","本轮回执 "+task.round_tokens+" token，未知用量 "+task.round_unknown+" 次。下方用量包含历史请求，疑点属于旧版。"));
        const reviewRows = subjects.filter(i=>task.semantic_review?.[i.id]);
        if (reviewRows.length) {
            const panel=node("details");
            panel.append(node("summary","人工复核清单 · "+reviewRows.length+" / "+subjects.length+" 段"));
            panel.addEventListener("toggle",()=>{
                if (!panel.open || panel.children.length>1) return;
                for (const i of reviewRows) {
                    panel.append(originalLink(i),node("strong",i.id+" · "+task.semantic_review[i.id].join("、")),
                        node("p",itemText(i)),node("pre",(i.stage ? i.stage.tex : i.tex)||"待翻译",{class:"tex-fragment"}));
                }
            });
            latest.append(panel);
        }
        if (task.sampled && missing) {
            const scope = new Set(task.requests.at(-1)?.ids);
            const results = subjects.filter(i=>scope.has(i.id) && i.tex);
            const panel = node("details");
            panel.append(node("summary","本批已保存 "+results.length+" 段，展开核对后再继续"));
            for (const i of results) {
                panel.append(originalLink(i),node("p",itemText(i),{class:"tex-original"}),node("p",i.tex));
            }
            latest.append(panel);
        }
        const artifacts = $("tex-files");
        const links = task.artifacts?.pdf && task.artifacts.source ? Object.entries(artifactNames) : [];
        artifacts.replaceChildren(...links.map(([key, title]) => node("a", title,
            {href: url + "/" + key + (key === "pdf" ? "?download=true" : ""), class: "button"})));
        if (task.runs?.length) {
            const runs = node("select","",{"aria-label":"运行日志"});
            for (const [i,id] of task.runs.entries()) runs.add(new Option((i?"历史":"本次")+" · "+id.slice(0,8),id));
            const link = node("a","导出脱敏报告",{class:"button"});
            const log = node("pre","",{class:"tex-fragment"});
            const update = ()=>{ link.href=url+"/trace/"+runs.value+"?export=true"; log.textContent=""; };
            runs.onchange=update;
            update();
            artifacts.append(runs,button("打开本次日志",async()=>{
                try {
                    const result=await request(url+"/trace/"+runs.value);
                    log.textContent=result.summary+"\n"+result.events.map(e=>JSON.stringify(e)).join("\n");
                } catch (e) {feedback.textContent=e.message;}
            }),link,log);
            async function privateData(remove) {
                if (remove && !confirm("删除本次所有加密失败候选？")) return;
                try {
                    const data=await request(url+"/trace/"+runs.value+"/private?delete="+remove,"POST");
                    log.textContent=remove?"已删除":data.length?JSON.stringify(data,null,2):"未留存或已过期，证据不足。";
                } catch(e) { feedback.textContent=e.message; }
            }
            artifacts.append(button("查看本机失败候选",()=>privateData(false)),button("删除本次候选",()=>privateData(true)));
        }
        if (task.artifacts?.draft) artifacts.append(node("a","草稿源码",{href:url+"/draft"}));
        if (["TEX_COMPILE_FAILED","TEX_PREFLIGHT_FAILED","RETRANSLATION_QUALITY_FAILED","TEX_ISSUES_PENDING"].includes(task.error?.code) && task.artifacts?.log) {
            artifacts.append(node("a", "查看编译日志", {href: url + "/log"}));
        }
        const actions = $("tex-actions");
        actions.replaceChildren();
        if (["queued", "running"].includes(task.state)) actions.append(button(task.stage==="final_review"?"停止等待（仍可能计费）":"暂停", () => action("pause")));
        if (task.history?.length) {
            const pick = node("select","",{"aria-label":"历史版本"});
            for (const h of task.history) pick.add(new Option(new Date(h.created_at).toLocaleString()+" · "+h.version.slice(0,6),h.version));
            pick.value = task.readable;
            artifacts.append(pick,button("切换阅读版本",()=>action("switch",{version:pick.value})));
        }
        if (!active.has(task.state) && task.stage) {
            actions.append(button(task.stage==="compile" ? "继续本地编译" : "继续", () => action("resume"),{class:"primary"}));
            if (task.regenerating && task.state==="paused" && task.stage==="retry") {
                if (task.failed_count) actions.append(button("只重试失败的 "+task.failed_count+" 段",()=>action("repair_stage")));
                if (task.unsent_count) actions.append(button("跳过异常，继续未发送章节（"+task.unsent_count+" 段）",()=>action("skip_stage")));
            }
            if (task.regenerating) actions.append(button("放弃本轮重译",()=>action("discard")));
        }
        const failed = task.items.find(i=>i.id===task.failed_id);
        if (failed && task.error) {
            const locate=originalLink(failed);
            locate.textContent="查看失败位置 · 第 "+itemPage(failed)+" 页";
            actions.append(locate);
        }
        if (!active.has(task.state) && !task.regenerating) {
            if (missing && !task.can_start && !task.stage && task.translation) {
                const ids = subjects.filter(item => item.revision === 0).map(item => item.id);
                const submit=(name,ids)=>action(name,{ids,binding:task.translation,generation:task.generation});
                if (!task.sampled && task.sample_ids.length && task.sample_ids.length < ids.length)
                    actions.append(button("先补译 "+task.sample_ids.length+" 段",()=>submit("sample",task.sample_ids),{id:"tex-sample",class:"primary"}));
                actions.append(button((task.sampled?"继续补译剩余 ":"补齐剩余 ")+ids.length+" 段",()=>submit("fill",ids),{id:"tex-fill-missing",class:task.sampled?"primary":""}));
            }
            if (task.references_updated || doubts && !missing || !task.can_start) actions.append(button("重新编译中文 PDF", () => action("compile")));
            actions.append(button("编译并导出完整译文", () => action("publish"),
                {class: "primary", ...(task.pending_review || doubts || missing ? {disabled: ""} : {})}));
        }
        const config = JSON.stringify([task.state, task.can_start, task.translation, task.review, task.binding_details, task.needs_rebind,
            task.regenerating, task.unavailable_operations, connections,
            task.input_rate, task.output_rate, task.cost_limit, task.error?.code]);
        if (config !== settingsKey) { settingsKey = config; settings(); }
        const latestRows = JSON.stringify([task.state, task.items, task.sections, task.issues]);
        if (latestRows !== rowKey) { rowKey = latestRows; rows(); }
        const revisions = new Map(task.items.map((item) => [item.id, item.revision]));
        const latestIssues = JSON.stringify([task.state, task.issues, task.issues.map((issue) => revisions.get(issue.item_id))]);
        if (latestIssues !== issueKey) {
            issueKey = latestIssues;
            if (edit) $("tex-usage").before($("tex-editor"));
            issues();
        }
        const usageStamp = JSON.stringify([task.usage, task.requests, task.cost_limit, task.binding_details]);
        if (usageKey !== usageStamp) {
            usageKey = usageStamp;
            renderUsage(task, $("tex-usage-rows"), rawBindingLabel);
        }
        $("tex-scope").hidden = false;
        $("tex-usage").hidden = false;
    }

    filter.addEventListener("change", () => rows());
    const timer = window.visibleInterval(async () => {
        if (!dialog.open || document.hidden || requestPending || poll || !task || !active.has(task.state)) return;
        poll = true;
        const current = generation;
        try {
            const next = await request(url);
            if (next && current === generation) accept(next);
        } catch (error) { feedback.textContent = error.message; }
        finally { poll = false; }
    }, 1800);

    dialog.addEventListener("close", () => clearInterval(timer), {once:true});
    return async function open() {
        if (!dialog.open) dialog.showModal();
        for(const a of $("tex-sections").children){
            const target=dialog.querySelector(a.hash);
            const sync=()=>a.hidden=target.hidden;
            sync();
            if(!a.bound){new MutationObserver(sync).observe(target,{attributes:true,attributeFilter:["hidden"]});a.bound=true}
            a.onclick=e=>{e.preventDefault();if(target.tagName==="DETAILS")target.open=true;target.scrollIntoView()};
        }
        if (settingsRefresh) return;
        settingsRefresh = true;
        feedback.textContent = "";
        try {
            const [existing, profile] = await Promise.all([request(url), request("/desktop/api/status").catch(() => null)]);
            if (profile?.model_connections) connections = profile.model_connections;
            if (!existing) {
                feedback.textContent = "尚无翻译任务，可在文献库中生成译文。";
                return;
            }
            $("tex-title").textContent = existing.title || "译文任务详情";
            accept(existing);
        } catch (error) { feedback.textContent = error.message; }
        finally { settingsRefresh = false; }
    };
}
