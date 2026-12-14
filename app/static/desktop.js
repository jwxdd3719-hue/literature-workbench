import {capabilities} from "./visual.js";
import {initModelRoles} from "./desktop-model-roles.js";
import {$, button, node, request, notice, submit, click} from "./desktop-common.js";
import {initLibrary} from "./desktop-library.js";
import {initReader} from "./desktop-reader.js";
import {initTasks} from "./desktop-tasks.js";
import {initModelConnections} from "./desktop-models.js";

const statusURL = "/desktop/api/status";
const tasksView = location.pathname === "/desktop/tasks";

window.workbenchClose = async () => {
    const status = await request(statusURL+"?view=activity").catch(() => null);
    if (status?.exit_blocked !== false) {
        if (!$("exit-dialog").open) $("exit-dialog").showModal();
    } else parent.pywebview?.api.close();
};
click("exit-accept", () => parent.pywebview?.api.close());
for (const control of document.querySelectorAll("[data-dismiss]")) {
    control.addEventListener("click", () => $(control.dataset.dismiss).close());
}
for (const control of document.querySelectorAll("[data-browse]")) {
    control.addEventListener("click", async () => {
        try {
            const path = await parent.pywebview.api.choose(control.dataset.browse, "文献工作台备份.zip");
            if (path) $(control.dataset.for).value = path;
        } catch {
            notice("无法打开文件选择对话框，可输入本机完整路径。", true);
        }
    });
}

async function openLibrary(path, create) {
    if(!await parent.prepareSwitch())return;
    const shell = parent.document.body;
    shell.inert = true;
    notice("正在等待本地任务安全停止并打开文献库…");
    try {
        await request("/desktop/api/library", "POST", {path, create});
    } catch (error) {
        shell.inert = false;
        throw error;
    }
    for (const key of Object.keys(sessionStorage)) {
        if (key.startsWith("workbench.")) sessionStorage.removeItem(key);
    }
    parent.location.assign(tasksView ? "/desktop/tasks" : "/desktop");
}
submit($("open-library"), ({submitter}) => openLibrary($("library-path").value, submitter?.value === "create"));

function settings(status) {
    $("release-id").textContent = "版本 " + status.release.version +
        (status.release.candidate ? " " + status.release.candidate : "") + " · " + status.release.build;
    if (status.library) capabilities($("translation-settings"));
    else $("translation-settings").append("打开文献库后可设置费率与服务限制。");
    initModelRoles(status);
    initModelConnections(status.model_connections);

    submit($("backup-form"), async () => {
        notice("正在暂停写入并创建备份。");
        const result = await request("/desktop/api/backup", "POST", {
            path: $("backup-path").value, evidence: $("backup-evidence").value || null,
        });
        notice("已备份到 " + result.path + " · SHA-256 " + result.sha256);
    });
    let restored;
    submit($("restore-form"), async () => {
        $("open-restored").hidden = true;
        notice("正在校验备份并恢复到新目录。");
        restored = await request("/desktop/api/restore", "POST", {
            path: $("restore-path").value, parent: $("restore-parent").value, name: $("restore-name").value,
        });
        notice("SHA-256 校验通过。已恢复到 " + restored.path + "。");
        $("open-restored").hidden = false;
    });
    click("open-restored", () => openLibrary(restored.path, false));
    $("backup-form").querySelector("button.primary").disabled = !status.library;
}

async function start() {
    const status = await request(statusURL);
    const settingsView = location.pathname === "/desktop/settings";
    $("setup").hidden = Boolean(status.library) && !settingsView;
    const locationIndicator = $("library-location");
    locationIndicator.title = status.library || "";
    locationIndicator.textContent = status.library?.split(/[\\/]/).filter(Boolean).pop() || "未打开文献库";
    $("library-path").value = status.library || status.default_folder;
    for (const link of document.querySelectorAll("[data-needs-library]")) link.hidden = !status.library;
    if (status.notice) notice(status.notice, true);
    $(settingsView ? "nav-settings" : tasksView ? "nav-tasks" : "nav-library").setAttribute("aria-current", "page");
    if (settingsView) {
        $("settings").hidden = false;
        settings(status);
        const grid = document.querySelector(".settings-grid");
        const menu = node("nav", "", {"aria-label":"设置分类"});
        grid.before(menu);
        $("translation-settings").after($("setup"));
        for (const label of new Set([...grid.children].map(panel => panel.dataset.group))) {
            menu.append(button(label, () => {
                for (const panel of grid.children) panel.hidden = panel.dataset.group !== label;
                for (const item of menu.children) item.setAttribute("aria-pressed", String(item.textContent === label));
            }));
        }
        menu.firstChild.click();
    } else if (location.pathname==="/desktop/research" && status.library) {
        document.body.dataset.workspace="true";
        $("research").hidden=false;
        await (await import("./research.js")).manager();
    } else if (tasksView) {
        document.body.dataset.workspace = "true";
        $("tasks").hidden = false;
        if (status.library) initTasks();
        else $("tasks-heading").after($("setup"));
    } else if (status.library) {
        if (document.body.dataset.paper) {
            $("reader").hidden = false;
            await initReader(Number(document.body.dataset.paper), status);
        } else {
            document.body.dataset.workspace = "true";
            $("library").hidden = false;
            initModelRoles(status);
            await initLibrary(status);
        }
    }
}
start().catch((error) => notice(error.message, true));
