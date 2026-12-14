/** Each document is bound at render time. Never replay a mutation after a switch. */
const meta = document.querySelector('meta[name="library-session"]');
const header = "X-Library-Session";

export function sessionHeaders(initial) {
    const headers = new Headers(initial);
    if (meta?.content) headers.set(header, meta.content);
    return headers;
}

function renew(win, previous, current) {
    const tag = win.document.querySelector('meta[name="library-session"]');
    if (tag?.content === previous) {
        tag.content = current;
        win.dispatchEvent(new win.CustomEvent("workbench-session", {detail:{previous,current}}));
    }
    for (const frame of win.document.querySelectorAll("iframe")) {
        if (frame.contentDocument) renew(frame.contentWindow, previous, current);
    }
}

export async function sessionFetch(url, options = {}) {
    if (!meta || /^(GET|HEAD|OPTIONS)$/i.test(options.method || "GET")) return fetch(url, options);
    if (new URL(url, location.href).origin !== location.origin) throw Error("仅允许本机操作");
    const previous = meta.content;
    const response = await fetch(url, {...options, headers:sessionHeaders(options.headers)});
    // Only the server can attest that the same library was reopened, even on backup failure.
    const current = response.headers.get(header);
    if (previous && current && previous !== current) renew(top, previous, current);
    return response;
}
