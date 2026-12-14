import {$, api, node, request, submit} from "./desktop-common.js";
import {researchDetail} from "./research.js";
import {collectionPath} from "./desktop-collections.js";
import {translationActions} from "./translation-actions.js";

export function setupWorkspaceDetail({categories, collections, beforeNavigate, organizationSaved}) {
    let selected = null;
    const actions = translationActions($("detail-actions"), id => {
        beforeNavigate();
        parent.navigate("/desktop/papers/" + id + "?read=zh");
    }, id => { if (selected === id) return show(id, {quiet:true}); });
    let sequence = 0;
    let saved;
    let saving = false;
    const category = $("detail-category");
    const tags = $("detail-tags");
    const message = $("detail-edit-message");
    const form = $("detail-organization");
    const endpoint = (id) => api + "/papers/" + id + "/workspace-detail";
    const categoryValue = (data) => data.category ? String(data.category.id) : "";
    const tagText = (data) => data.tags.map((tag) => tag.name).join("\n");

    function dirty() {
        return saved && (category.value !== categoryValue(saved) || tags.value !== tagText(saved));
    }

    function showOrganization(data) {
        const options = [node("option", "未分类", {value: ""})];
        for (const item of categories()) {
            if (item.active || item.id === data.category?.id) options.push(node("option", item.name, {value: item.id}));
        }
        if (data.category && !options.some((item) => item.value === categoryValue(data))) {
            options.push(node("option", data.category.name, {value: data.category.id}));
        }
        category.replaceChildren(...options);
        category.value = categoryValue(data);
        tags.value = tagText(data);
    }

    function render(data, preserveInput) {
        researchDetail(data);
        $("detail-empty").hidden = true;
        $("detail-content").hidden = false;
        $("detail-title").textContent = data.title_zh || data.title || data.original_name;
        $("detail-original-title").textContent = data.title_zh && data.title ? data.title : "";
        $("detail-meta").textContent = [...data.authors, data.year].filter(Boolean).join(" · ");
        const doi = $("detail-doi");
        doi.hidden = !data.doi_url;
        doi.textContent = data.verified_doi || "";
        if (data.doi_url) doi.href = data.doi_url;
        else doi.removeAttribute("href");
        const fallback = data.abstract_source_status === "missing" ? "尚未提取到摘要，可在阅读笔记中补全。" : "尚无已保存的中文摘要。";
        $("detail-abstract").textContent = data.abstract_translation?.text_zh || fallback;
        $("detail-collections").textContent =
            data.collections.map((item) => collectionPath(collections, item.id) || item.name).join("、") || "尚未归入收藏夹";
        const current = sequence;
        if (saved?.id !== data.id) actions.reset();
        request(api + "/papers/" + data.id + "/reading").then(info => {
            if (current === sequence) actions.update(data.id, info);
        }).catch(() => {
            if (current === sequence) actions.unavailable(data.id);
        });
        const base="/desktop/papers/"+data.id;
        $("detail-reader").href=base+"?read=original";
        $("show-notes").href=base+"?panel=notes";
        $("show-refs").href=base+"?panel=refs";
        $("edit-tags").href="/papers/"+data.id+"?classic=1#organization";
        if (!preserveInput && (saved?.id !== data.id || saved.organization_version !== data.organization_version)) {
            showOrganization(data);
        }
        // A poll may update the display while the user edits against the earlier version.
        saved = preserveInput ? {...data, category: saved.category, tags: saved.tags,
            organization_version: saved.organization_version} : data;
    }

    async function show(id, {quiet = false} = {}) {
        if (quiet && (id !== selected || saving)) return;
        const stamp = ++sequence;
        const switching = id !== selected || !id;
        selected = id;
        if (switching) {
            saved = null;
            message.textContent = "";
            $("detail-content").hidden = true;
            $("detail-empty").hidden = false;
            $("detail-empty").textContent = id ? "正在读取文献详情…" : "选择一篇文献查看详情。";
        }
        if (!id) return;
        try {
            const data = await request(endpoint(id));
            if (stamp === sequence) render(data, Boolean(dirty()));
        } catch (error) {
            if (stamp === sequence && !quiet) {
                $("detail-empty").hidden = false;
                $("detail-empty").textContent = error.message;
            }
        }
    }

    $("detail-reader").addEventListener("click", beforeNavigate);
    submit(form, async () => {
        if (!dirty() || saving) return;
        saving = true;
        ++sequence;
        const id = selected;
        const draftCategory = category.value;
        const draftTags = tags.value;
        const body = {expected_version: saved.organization_version};
        if (draftCategory !== categoryValue(saved)) body.category_id = draftCategory ? Number(draftCategory) : null;
        if (draftTags !== tagText(saved)) body.tags = draftTags.split(/\r?\n/).map((text) => text.trim()).filter(Boolean);
        try {
            await request(api + "/papers/" + id + "/organization", "PATCH", body);
            if (selected === id) {
                saved = null;
                await show(id);
                message.textContent = "已保存。";
            }
            await organizationSaved(id);
        } catch (error) {
            if (error.code !== "ORGANIZATION_CHANGED" || selected !== id) throw error;
            const latest = await request(endpoint(id));
            if (selected !== id) return;
            saved = null;
            render(latest, false);
            if ("category_id" in body) category.value = draftCategory;
            if ("tags" in body) tags.value = draftTags;
            message.textContent = "保存前分类或标签已更新。最新分类：" + (latest.category?.name || "未分类") +
                "。最新标签：" + (latest.tags.map((tag) => tag.name).join("、") || "无") + "。请核对草稿后再次保存。";
        } finally {
            saving = false;
        }
    }, (error) => { message.textContent = error.message; });
    return {show};
}
