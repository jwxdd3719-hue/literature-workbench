import {request} from "./desktop-common.js";

const dialog = document.getElementById("desktop-classic-exit");
window.workbenchClose = async () => {
    const status = await request("/desktop/api/status?view=activity").catch(() => null);
    if (status?.exit_blocked !== false) {
        if (!dialog.open) dialog.showModal();
    } else window.pywebview?.api.close();
};
document.getElementById("desktop-classic-return").addEventListener("click", () => dialog.close());
document.getElementById("desktop-classic-accept").addEventListener("click", () => window.pywebview?.api.close());
