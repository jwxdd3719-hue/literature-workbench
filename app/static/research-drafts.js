import {$, button, notice, readState, storeState} from "./desktop-common.js";

// Keep drafts local to this window and library session. Never submit a recovered draft implicitly.
export function nodeDrafts(session) {
    const key = id => "workbench.node:" + id;
    let prefix = "workbench.nodeDrafts:" + session;
    const drafts = readState(prefix, {});
    let selected = readState(prefix + ":selected", null);
    function persist() {
        try {
            storeState(prefix, drafts);
            storeState(prefix + ":selected", selected);
        } catch {
            notice("本窗口存储空间不足，请先保存节点再刷新。", true);
        }
    }
    window.addEventListener("workbench-session", ({detail}) => {
        if (prefix !== "workbench.nodeDrafts:" + detail.previous) return;
        prefix = "workbench.nodeDrafts:" + detail.current;
        persist();
    });
    return {
        selected,
        dirty: () => Boolean(Object.keys(drafts).length),
        remove(id) { delete drafts[key(id)]; persist(); },
        bind(n, version, name, active, attrs, child, reset) {
            selected = n.id;
            const slot = key(n.id);
            const original = JSON.stringify([n.name, n.active, n.attrs, n.parent]);
            const draft = drafts[slot];
            const panel = $("rs-attrs");
            const message = document.createElement("div");
            message.id = "rs-draft-status";
            message.setAttribute("role", "status");
            const discard = button("放弃草稿", () => {
                if (confirm("放弃该节点的未保存修改？")) {
                    delete drafts[slot];
                    persist();
                    reset();
                }
            });
            panel.querySelector("h2").after(message);
            const stale = draft && draft.original !== original;
            if (draft) {
                name.value = draft.name;
                active.checked = draft.active;
                if (child) child.value = draft.child || "";
                Object.assign(attrs, draft.attrs);
                for (const input of panel.querySelectorAll(".attr-fields input")) input.value = attrs[input.placeholder] || "";
                message.replaceChildren(stale ? "原节点已变更，请复制草稿后放弃并核对新版本。" : "已恢复窗口草稿", discard);
                if (stale) {
                    for (const control of panel.querySelectorAll("input,select,button")) if (control !== discard) control.disabled = true;
                    for (const input of panel.querySelectorAll("input:not([type=checkbox])")) {
                        input.disabled = false;
                        input.readOnly = true;
                    }
                }
            }
            panel.oninput = event => {
                if (stale || ![name, active, child].includes(event.target) && !event.target.closest(".attr-fields")) return;
                const changed = name.value !== n.name || active.checked !== Boolean(n.active) || child?.value ||
                    Object.keys(attrs).some(k => attrs[k] !== (n.attrs[k] || ""));
                if (changed) {
                    drafts[slot] = {version, original, name:name.value, active:active.checked, attrs, child:child?.value};
                    message.replaceChildren("未保存 · 已保留窗口草稿", discard);
                } else {
                    delete drafts[slot];
                    message.replaceChildren();
                }
                persist();
            };
            persist();
        },
    };
}
