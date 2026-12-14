import {api, button, request} from "./desktop-common.js";

export const translationTaskLabels = {
    queued: "已排队", running: "进行中", waiting_retry: "等待重试",
    pausing: "正在暂停", paused: "已暂停", cancelling: "正在取消", cancelled: "已取消",
};

const actions = {pause: "暂停", resume: "继续", cancel: "取消"};
export function taskButtons(task, operate) {
    return (task?.actions || []).map((action) => button(actions[action], () => {
        const path = task.kind === "agent" ? "/agent-tasks/" : "/jobs/";
        return operate(() => request(api + path + task.id + "/control", "POST", {action}));
    }));
}
