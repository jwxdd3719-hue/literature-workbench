import {$, api, button, click, node, notice, request, submit} from "./desktop-common.js";

const endpoint = api + "/collections";

export function collectionPath(items, id) {
    const names = [];
    let item = items.get(id);
    while (item) {
        names.unshift(item.name);
        item = items.get(item.parent_id);
    }
    return names.join(" / ");
}

export function setupCollections({choose, changed, selectedPapers, expanded, saveExpanded}) {
    const items = new Map();
    const dialog = $("collection-dialog");
    const target = $("collection-target");
    let current = null;
    let archived = false;
    let action;

    async function refresh() {
        const result = await request(endpoint);
        items.clear();
        for (const item of result.items) items.set(item.id, item);
    }

    function render(selected, inArchive) {
        current = selected;
        archived = inArchive;
        const children = new Map();
        for (const item of items.values()) {
            if (!children.has(item.parent_id)) children.set(item.parent_id, []);
            children.get(item.parent_id).push(item);
        }
        const tree = $("collection-tree");
        function toggle(item, open) {
            if (open) expanded.add(item.id);
            else expanded.delete(item.id);
            saveExpanded();
            render(current, archived);
        }
        function focus(id) {
            tree.querySelector('[data-collection="' + id + '"]')?.focus();
        }
        function rows(parent) {
            return (children.get(parent) || []).map((item) => {
                const entry = node("li");
                const group = node("div", "", {class: "collection-row"});
                const open = expanded.has(item.id);
                const hasChildren = children.has(item.id);
                if (hasChildren) {
                    const caret = button(open ? "▾" : "▸", () => {
                        toggle(item, !open);
                        focus(item.id);
                    }, {class: "collection-caret", "aria-label": open ? "折叠 " + item.name : "展开 " + item.name,
                        "aria-expanded": open});
                    group.append(caret);
                } else group.append(node("span", "", {class: "collection-caret", "aria-hidden": "true"}));
                const label = button(item.name, () => choose(item.id, false).then(() => focus(item.id)).catch(fail),
                    {class: "scope-button", "data-collection": item.id, title: collectionPath(items, item.id),
                        "aria-pressed": !archived && current === item.id});
                label.addEventListener("keydown", (event) => {
                    if (event.key === "ArrowRight" && hasChildren) {
                        event.preventDefault();
                        if (open) focus(children.get(item.id)[0].id);
                        else { toggle(item, true); focus(item.id); }
                    } else if (event.key === "ArrowLeft") {
                        event.preventDefault();
                        if (hasChildren && open) { toggle(item, false); focus(item.id); }
                        else if (item.parent_id !== null) focus(item.parent_id);
                    } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
                        event.preventDefault();
                        const labels = [...tree.querySelectorAll("[data-collection]")];
                        labels[labels.indexOf(label) + (event.key === "ArrowDown" ? 1 : -1)]?.focus();
                    }
                });
                group.append(label);
                entry.append(group);
                if (hasChildren && open) {
                    const list = node("ul", "", {class: "collection-tree"});
                    list.append(...rows(item.id));
                    entry.append(list);
                }
                return entry;
            });
        }
        tree.replaceChildren(...rows(null));
        $("collection-empty").hidden = items.size > 0;
        $("current-tab").setAttribute("aria-pressed", String(!archived && current === null));
        $("archived-tab").setAttribute("aria-pressed", String(archived));
        $("collection-actions").hidden = current === null || archived;
        $("list-scope").textContent = archived ? "已归档" : collectionPath(items, current) || "全部文献";
        $("collection-summary").hidden = current === null || archived;
    }

    const fail = (error) => notice(error.message, true);
    const option = (id, label) => node("option", label, {value: id ?? ""});

    function open({title, description = "", label = "确认", name, targets, run}) {
        action = run;
        $("collection-dialog-title").textContent = title;
        $("collection-dialog-description").textContent = description;
        $("collection-name-label").hidden = name === undefined;
        $("collection-name").required = name !== undefined;
        $("collection-name").value = name ?? "";
        $("collection-target-label").hidden = !targets;
        target.replaceChildren(...(targets || []));
        $("collection-impact").hidden = true;
        $("collection-error").textContent = "";
        $("collection-submit").textContent = label;
        if (!dialog.open) dialog.showModal();
        if (name !== undefined) $("collection-name").focus();
        else if (targets) target.focus();
        else dialog.querySelector("[data-dismiss]").focus();
    }

    function editName(parent, row) {
        open({title: row ? "重命名收藏夹" : "新建收藏夹",
            description: parent ? "位置 · " + collectionPath(items, parent) : "位置 · 顶层收藏夹",
            label: "保存", name: row?.name || "", run: async () => {
                const name = $("collection-name").value;
                const saved = await (row ? request(endpoint + "/" + row.id, "PATCH", {name}) :
                    request(endpoint, "POST", {name, parent_id: parent}));
                if (parent) expanded.add(parent);
                await refresh();
                await changed(row ? current : saved.id);
            }});
    }

    function move() {
        const row = items.get(current);
        const moved = new Set([row.id]);
        for (const item of items.values()) {
            for (let ancestor = item; ancestor; ancestor = items.get(ancestor.parent_id)) {
                if (ancestor.id !== row.id) continue;
                moved.add(item.id);
                break;
            }
        }
        const targets = [option(null, "顶层收藏夹")];
        for (const item of items.values()) {
            const entry = option(item.id, collectionPath(items, item.id));
            entry.disabled = moved.has(item.id);
            targets.push(entry);
        }
        open({title: "移动收藏夹", description: collectionPath(items, row.id), targets, label: "移动", run: async () => {
            const parent = target.value ? Number(target.value) : null;
            await request(endpoint + "/" + row.id, "PATCH", {parent_id: parent});
            if (parent) expanded.add(parent);
            await refresh();
            await changed(row.id);
        }});
        target.value = row.parent_id ?? "";
    }

    async function previewDelete(id) {
        const url = endpoint + "/" + id;
        const impact = await request(url + "/delete-preview");
        open({title: "删除收藏夹", description: "将删除 " + impact.items.length + " 个收藏夹和 " + impact.memberships +
            " 条归属，涉及 " + impact.papers + " 篇不同论文。论文、原 PDF、译文及校订仍可在文献库使用。",
            label: "确认删除", run: async () => {
                try {
                    await request(url + "?confirmation=" + impact.confirmation, "DELETE");
                } catch (error) {
                    if (error.code === "COLLECTION_CHANGED") await previewDelete(id);
                    throw error;
                }
                await refresh();
                await changed(null);
            }});
        const list = $("collection-impact");
        list.replaceChildren(...impact.items.map((item) => node("li", collectionPath(items, item.id) || item.name)));
        list.hidden = false;
    }

    async function editMemberships(operation) {
        const ids = selectedPapers();
        const adding = operation === "add";
        if (!ids.length) return;
        if (ids.length > 500) throw new Error("一次最多整理 500 篇论文。");
        const options = adding ? [...items.values()] :
            (await request(api + "/collection-membership-options", "POST", {paper_ids: ids})).items;
        if (!options.length) throw new Error(adding ? "请先新建一个收藏夹。" : "所选论文暂无可移出的收藏夹。");
        const targets = [option(null, "请选择收藏夹"), ...options.map((item) => option(item.id,
            (collectionPath(items, item.id) || item.name) + (adding ? "" : "（移出 " + item.paper_count + " 篇）")))];
        open({title: adding ? "归入收藏夹" : "移出收藏夹", description: "已选 " + ids.length + " 篇论文。",
            label: adding ? "确认归入" : "确认移出", targets, run: async () => {
                if (!target.value) throw new Error("请选择要操作的收藏夹。");
                const result = await request(endpoint + "/" + target.value + "/memberships", "PATCH",
                    {operation, paper_ids: ids});
                await changed(current, archived, true);
                notice((adding ? "已归入 " : "已移出 ") + result.changed + " 篇论文。" +
                    (result.already_satisfied ? " 其余 " + result.already_satisfied + " 篇无需变更。" : ""));
            }});
    }

    submit($("collection-form"), async () => { await action(); dialog.close(); },
        (error) => { $("collection-error").textContent = error.message; });
    click("current-tab", () => choose(null, false));
    click("archived-tab", () => choose(null, true));
    click("new-collection", () => editName(null));
    click("new-subcollection", () => editName(current));
    click("rename-collection", () => editName(items.get(current).parent_id, items.get(current)));
    click("move-collection", move);
    click("delete-collection", () => previewDelete(current));
    click("add-memberships", () => editMemberships("add"));
    click("remove-memberships", () => editMemberships("remove"));
    return {items, refresh, render};
}
