import {$, click, node, notice, request, submit} from "./desktop-common.js";

const connectionsUrl = "/desktop/api/connections";

export function initModelConnections(initial) {
    let items = initial;
    const select = $("model-connection");
    const versions = $("model-version");
    const current = () => items.find((item) => item.connection_id === select.value);
    const historicalVersion = () => current()?.history?.find((item) => item.version === Number(versions.value));

    function fill() {
        const selected = current();
        const historical = historicalVersion();
        const endpoint = historical || selected;
        $("model-connection-name").value = selected?.name || "";
        $("base-url").value = endpoint?.base_url || "";
        $("model-names").value = endpoint?.models.join("\n") || "";
        for (const id of ["model-connection-name", "base-url", "model-names"]) $(id).disabled = Boolean(historical);
        $("model-key").value = "";
        $("clear-key").checked = false;
        $("clear-key").disabled = !endpoint?.has_key;
        $("default-model-connection").checked = Boolean(selected?.is_default || !items.length);
        $("default-model-connection").disabled = Boolean(historical || selected?.is_default || !items.length);
        $("delete-model-connection").hidden = !selected || Boolean(historical);
        $("save-model-connection").textContent = historical ? "保存此版本凭据" : "保存连接";
        $("model-status").textContent = endpoint ? `版本 ${endpoint.version} · ${endpoint.has_key ?
            "已保存 API Key。留空可保留密钥。" : "未保存 API Key。"} ${historical ?
                "此端点供已绑定的任务使用。" : "更改地址会创建新版本。"}` : "";
    }

    function fillVersions(preferred) {
        const selected = current();
        $("model-history").hidden = !selected?.history?.length;
        const choices = selected ? [selected, ...(selected.history || [])] : [];
        versions.replaceChildren(...choices.map((item) => node("option", `版本 ${item.version} · ${item.base_url}`, {value: item.version})));
        if (preferred && choices.some((item) => item.version === preferred)) versions.value = String(preferred);
        fill();
    }

    function render(identifier, preferred) {
        select.replaceChildren(...items.map((item) => node("option", item.name + (item.is_default ? "（默认）" : ""),
            {value: item.connection_id})), node("option", "添加连接", {value: ""}));
        select.value = identifier || items.find((item) => item.is_default)?.connection_id || "";
        fillVersions(preferred);
    }

    select.addEventListener("change", () => fillVersions());
    versions.addEventListener("change", fill);
    render();
    request(connectionsUrl).then((latest) => {
        items = latest.items;
        $("import-legacy-models").hidden = !latest.can_import_legacy;
        render(select.value, Number(versions.value));
    }).catch((error) => notice(error.message, true));
    click("import-legacy-models", async () => {
        if (!confirm("复用旧版的模型地址、名称及 Windows 凭据？此操作不会连接模型，也不会开启自动分析。")) return;
        const result = await request(connectionsUrl + "/import-legacy", "POST");
        items = result.items;
        render(result.connection_id);
        $("import-legacy-models").hidden = true;
        parent.invalidateResearch?.();
        window.dispatchEvent(new Event('activate'));
        notice("旧版模型配置已复用。可在「翻译与终审」中选择翻译模型。");
    });
    submit($("model-config"), async () => {
        const selected = current();
        const version = historicalVersion();
        const credential = {key: $("model-key").value, clear: $("clear-key").checked};
        const result = version ? await request(`${connectionsUrl}/${selected.connection_id}/versions/${version.version}/credential`,
            "PUT", credential) : await request(selected ? `${connectionsUrl}/${selected.connection_id}` : connectionsUrl,
            selected ? "PUT" : "POST", {
                name: $("model-connection-name").value, base_url: $("base-url").value,
                models: $("model-names").value.split(/\r?\n/).map((value) => value.trim()).filter(Boolean),
                make_default: $("default-model-connection").checked, ...credential,
            });
        items = result.items;
        render(result.connection_id, version?.version);
        parent.invalidateResearch?.();
        window.dispatchEvent(new Event('activate'));
        notice("模型连接已保存。");
    });

    click("delete-model-connection", async () => {
        const selected = current();
        if (!selected || !window.confirm(`删除连接「${selected.name}」及其凭据？使用此连接的任务需要重新绑定。`)) return;
        const result = await request(`${connectionsUrl}/${selected.connection_id}`, "DELETE");
        items = result.items;
        render();
        parent.invalidateResearch?.();
        window.dispatchEvent(new Event('activate'));
        notice("模型连接已删除。");
    });
}
