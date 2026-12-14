import {sessionFetch} from "./library-session.js";
export const $ = (id) => document.getElementById(id);
export const api = "/api/v1";

export function node(tag, text, attributes = {}) {
    const element = document.createElement(tag);
    element.textContent = text ?? "";
    for (const [name, value] of Object.entries(attributes)) element.setAttribute(name, value);
    return element;
}

export function button(text, click, attributes = {}) {
    const control = node("button", text, {type: "button", ...attributes});
    control.addEventListener("click", click);
    return control;
}

export async function request(url, method = "GET", value) {
    const options = {method};
    if (value instanceof FormData) options.body = value;
    else if (value !== undefined) {
        options.headers = {"Content-Type": "application/json"};
        options.body = JSON.stringify(value);
    }
    const response = await sessionFetch(url, options);
    const payload = await response.json();
    if (!response.ok) {
        throw Object.assign(new Error(payload.error?.message || "操作未完成。"),
            {status: response.status, code: payload.error?.code});
    }
    return payload;
}

let noticeTimer;
export function notice(text = "", error = false) {
    clearTimeout(noticeTimer);
    $("notice").onclick = () => { $("notice").hidden = true; };
    if (text && !error) noticeTimer = setTimeout(() => { $("notice").hidden = true; }, 4000);
    $("notice").hidden = !text;
    $("notice").textContent = text;
    $("notice").dataset.error = String(error);
}

export function submit(form, action, feedback = (error) => notice(error.message, true)) {
    form.addEventListener("submit", async (event) => {
        event.preventDefault();
        if(form.dataset.busy)return;
        form.dataset.busy="1";
        const controls = [...form.querySelectorAll("button")].filter((control) => !control.disabled);
        for (const control of controls) control.disabled = true;
        try {
            await action(event);
        } catch (error) {
            feedback(error);
        } finally {
            delete form.dataset.busy;
            for (const control of controls) control.disabled = false;
        }
    });
}

export function click(id, action, feedback = (error) => notice(error.message, true)) {
    $(id).addEventListener("click", async () => {
        try { await action(); } catch (error) { feedback(error); }
    });
}

export function readState(key, fallback) {
    try { return JSON.parse(sessionStorage.getItem(key)) || fallback; } catch { return fallback; }
}

export function storeState(key, value) {
    sessionStorage.setItem(key, JSON.stringify(value));
}
export function effortLabel(effort, fallback = "沿用原策略") {
    return ({none:"关闭思考", minimal:"最低", low:"低", medium:"中", high:"高", xhigh:"很高", max:"最高"})[effort] || fallback;
}
