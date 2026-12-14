import {sessionFetch} from "./library-session.js";
export async function fetchJSON(url, options) {
    const response = await sessionFetch(url, options);
    const data = await response.json();
    if (!response.ok) {
        const error = new Error(data.error?.message || "操作失败，请稍后重试。");
        error.code = data.error?.code;
        error.details = data.error;
        throw error;
    }
    return data;
}

export function jsonRequest(method, value) {
    return {method, headers: {"Content-Type": "application/json"}, body: JSON.stringify(value)};
}

export function showMessage(element, text = "") {
    element.textContent = text;
    element.hidden = !text;
}
