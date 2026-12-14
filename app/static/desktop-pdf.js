import {sessionHeaders} from "./library-session.js";
import {translationActions} from "./translation-actions.js";
import {$, click, node, notice, request} from "./desktop-common.js";

function pdfPane(path, panel, prefix, overlay) {
    const element = key => $(prefix + "-" + key);
    const scroll = element("scroll"), image = element("image"), sheet = image.parentElement;
    const highlight = element("highlight"), layer = element("text"), searchBox = element("query");
    const positions = new Map();
    let kind, file, position, renderId = 0, loading = false, timer;
    let hits = [], matchIndex = -1, lastQuery = "", marks = [];

    const base = () => path + "/reading/" + kind + "/" + file.version;
    const scale = () => {
        sheet.style.width = position.zoom * 100 + "%";
        sheet.style.maxWidth = 940 * position.zoom + "px";
        element("zoom").textContent = Math.round(position.zoom * 100) + "%";
    };

    function persist() {
        clearTimeout(timer);
        if (!position || panel.hidden || window.frameElement?.hidden) return;
        if (!loading) {
            position.scroll = Math.max(0, scroll.scrollTop);
            position.horizontal = Math.max(0, scroll.scrollLeft);
        }
        const destination=path+"/reading/"+kind, body=JSON.stringify(position);
        const headers=sessionHeaders({"Content-Type":"application/json"});
        window.positionWrites=(window.positionWrites||Promise.resolve()).then(()=>fetch(destination,{
            method: "PUT", headers, keepalive: true,
            body,
        })).then(r=>{if(!r.ok)throw Error()}).catch(() => notice("阅读位置未保存。", true));
    }

    function alignTextLayer() {
        const width = image.clientWidth, height = image.clientHeight;
        if (!width || !height) return;
        // Applying all font sizes before measuring avoids one synchronous layout per PDF span.
        const spans = Array.from(layer.children);
        for (const span of spans) span.style.fontSize = Math.max(1, Number(span.dataset.height) * height) + "px";
        const scales = spans.map(span => Number(span.dataset.width) * width / (span.offsetWidth || 1));
        spans.forEach((span, i) => { span.style.transform = "scaleX(" + scales[i] + ")"; });
    }
    new ResizeObserver(alignTextLayer).observe(image);
    scroll.addEventListener("scroll", () => {
        if (!position || loading || panel.hidden) return;
        clearTimeout(timer);
        timer = setTimeout(persist, 350);
    });
    window.addEventListener("pagehide", persist);
    window.addEventListener("deactivate",persist);
    window.addEventListener("activate",()=>requestAnimationFrame(()=>{
        if(position&&!panel.hidden&&!window.frameElement.hidden){
            scroll.scrollTop=position.scroll;scroll.scrollLeft=position.horizontal;
        }
    }));

    async function draw(page, {restore = false, hit = null} = {}) {
        const id = ++renderId;
        const total = file.pages;
        const documentURL = base();
        position.page = Math.max(1, Math.min(total, Math.floor(Number(page)) || 1));
        if (!restore) position.scroll = position.horizontal = 0;
        loading = true;
        const pageNumber = position.page;
        element("page").max = total;
        element("page").value = pageNumber;
        element("total").textContent = "/ " + total;
        element("prev").disabled = pageNumber === 1;
        element("next").disabled = pageNumber === total;
        scale();
        layer.replaceChildren();
        highlight.replaceChildren();

        const sourceURL = path + "/pdf/pages/" + pageNumber;
        image.alt = (kind === "original" ? "原文 PDF" : "中文 PDF") + " 第 " + pageNumber + " 页";
        image.src = kind === "original" ? sourceURL : documentURL + "/image?page=" + pageNumber;
        persist();

        const imageReady = image.decode().then(() => {
            if (id !== renderId || panel.hidden) return false;
            scroll.scrollTop = position.scroll;
            scroll.scrollLeft = position.horizontal;
            loading = false;
            alignTextLayer();
            return true;
        }).catch(() => {
            if (id === renderId && !panel.hidden) {
                loading = false;
                notice("无法显示 PDF 页面，请检查本地文件。", true);
            }
            return false;
        });

        const textReady = request(documentURL + "/text?page=" + pageNumber).then(items => {
            if (id !== renderId || panel.hidden) return;
            layer.replaceChildren(...items.map(([text, x, y, width, height]) => {
                const span = node("span", text);
                span.style.left = x * 100 + "%";
                span.style.top = y * 100 + "%";
                span.dataset.width = width;
                span.dataset.height = height;
                return span;
            }));
            alignTextLayer();
        }).catch(() => {
            if (id === renderId && !panel.hidden) notice("本页文字暂不可用。", true);
        });

        const boxes = marks.filter(place => place.page === pageNumber && place.bbox).map(place => place.bbox);
        if (hit) {
            if (await imageReady) overlay(scroll, highlight, hit, hit.boxes);
        } else if (boxes.length && kind === "original") {
            const [ready, geometry] = await Promise.all([imageReady, request(sourceURL + "/geometry")]);
            if (ready && id === renderId) overlay(scroll, highlight, geometry, boxes);
        }
        await Promise.all([imageReady, textReady]);
    }

    async function show(nextKind, nextFile, page, places = []) {
        const wasHidden = panel.hidden;
        const newFile = file?.version !== nextFile.version;
        if(!newFile) kind=nextKind;
        panel.hidden = false;
        if (!wasHidden && !newFile && page == null) return;
        if (!wasHidden && newFile) persist();
        if (newFile) {
            kind = nextKind;
            file = nextFile;
            if (!positions.has(file.version)) {
                const {page = 1, zoom = 1, scroll = 0, horizontal = 0} = file.position || {};
                positions.set(file.version, {version: file.version, page, zoom, scroll, horizontal});
            }
            position = positions.get(file.version);
            hits = [];
            lastQuery = "";
            searchBox.value = "";
            element("matches").textContent = "";
        }
        if (newFile || page != null) marks = places;
        await draw(page ?? position.page, {restore: page == null});
    }

    function hide() {
        if (panel.hidden) return;
        persist();
        ++renderId;
        panel.hidden = true;
    }

    click(prefix + "-prev", () => draw(position.page - 1));
    click(prefix + "-next", () => draw(position.page + 1));
    element("page").addEventListener("change", () =>
        draw(element("page").value).catch(error => notice(error.message, true)));
    for (const [control, step] of [["zoom-in", .25], ["zoom-out", -.25], ["zoom", 0]]) {
        click(prefix + "-" + control, () => {
            const previous = position.zoom;
            position.zoom = step ? Math.max(.5, Math.min(4, previous + step)) : 1;
            scale();
            scroll.scrollTop *= position.zoom / previous;
            scroll.scrollLeft *= position.zoom / previous;
            persist();
        });
    }

    async function search(step) {
        const query = searchBox.value.trim();
        const documentURL = base();
        if (!query) return;
        if (lastQuery !== query) {
            const results = await request(documentURL + "/search?q=" + encodeURIComponent(query));
            if (panel.hidden || documentURL !== base() || searchBox.value.trim() !== query) return;
            hits = results.flatMap(result => result.boxes.map(box => ({...result, boxes: [box]})));
            matchIndex = step > 0 ? -1 : 0;
            lastQuery = query;
        }
        if (!hits.length) {
            highlight.replaceChildren();
            element("matches").textContent = "无匹配";
            return;
        }
        matchIndex = (matchIndex + step + hits.length) % hits.length;
        element("matches").textContent = (matchIndex + 1) + "/" + hits.length;
        await draw(hits[matchIndex].page, {hit: hits[matchIndex]});
    }

    click(prefix + "-find", () => search(1));
    click(prefix + "-back", () => search(-1));
    searchBox.addEventListener("keydown", event => {
        if (event.key === "Enter") element(event.shiftKey ? "back" : "find").click();
    });
    return {show, hide, focusSearch: () => searchBox.select()};
}

export async function setupPDF(path, link, initialPage, overlay) {
    const originalPanel = $("original-pane"), translationPanel = $("translation-pane");
    const original = pdfPane(path, originalPanel, "pdf", overlay);
    const translation = pdfPane(path, translationPanel, "zh-pdf", overlay);
    const selection = $("pdf-version");
    const buttons = {original: $("read-original"), compare: $("read-compare"), translation: $("read-zh")};
    let info = await request(path + "/reading");
    let view, translationKind, activePane = original, follow = false;
    let refreshId = 0, choiceId = 0;
    const id = Number(document.body.dataset.paper);
    const actions = translationActions($("reader-actions"), null, (_, submitted) => {
        follow = submitted;
        return refresh();
    });
    const latest = () => (info.files.draft || info.files.published)?.version;
    const defaultKind = () => info.files.draft ? "draft" : info.files.published ? "published" : null;
    const date = value => new Date(value).toLocaleString("zh-CN",{hour12:false});
    const historical = key => key?.startsWith("history-");
    let oldFile;

    async function choose(key) {
        const seq = ++choiceId;
        if (historical(key)) {
            const version = key.slice(8);
            const file = await request(path + "/reading/history/" + version);
            if (seq !== choiceId) return;
            oldFile = file;
        }
        translationKind = key;
    }

    function updateControls() {
        for (const [mode, control] of Object.entries(buttons)) {
            control.setAttribute("aria-pressed", String(mode === view));
            if (mode !== "original") {
                control.hidden = !translationKind;
                control.disabled = !translationKind;
            }
        }
        $("pdf-panes").dataset.view = view;
        actions.update(id, info);
        if (!translationKind) return;
        const choices = [];
        if (info.files.draft) choices.push(new Option(info.version_labels?.[info.files.draft.version]||"草稿", "draft"));
        if (info.files.published) choices.push(new Option("正式版", "published"));
        for (const previous of info.history) {
            choices.push(new Option((info.version_labels?.[previous.version]||"历史版")+" · " + date(previous.created_at), "history-" + previous.version));
        }
        const keys = choices.map(o=>o.value+o.text).join(",");
        if (selection.dataset.keys !== keys) {
            selection.replaceChildren(...choices);
            selection.dataset.keys = keys;
        }
        selection.hidden = choices.length < 2;
        selection.value = translationKind;
        const file = historical(translationKind) ? oldFile : info.files[translationKind];
        $("zh-pdf-title").textContent = historical(translationKind) ? "历史译文"
            : "中文译文";
        $("pdf-legacy-draft").hidden = file.translation_only;
    }

    async function show(mode, page, places = []) {
        if (!historical(translationKind) && !info.files[translationKind]) translationKind = defaultKind();
        view = translationKind ? mode : "original";
        parent.recordMode?.(String(id),view,translationKind,latest());
        updateControls();
        if (view === "original") translation.hide();
        if (view === "translation") original.hide();
        const renders = [];
        if (view !== "translation") renders.push(original.show("original", info.files.original, page, places));
        if (view !== "original") renders.push(historical(translationKind)
            ? translation.show("history", oldFile)
            : translation.show(info.files[translationKind].visual?"history":translationKind, info.files[translationKind]));
        if (view !== "compare") activePane = view === "original" ? original : translation;
        await Promise.all(renders);
    }

    for (const [mode, control] of Object.entries(buttons)) {
        click(control.id, async () => {
            follow = false;
            await show(mode);
            const url = new URL(location.href);
            url.searchParams.set("read", view);
            history.replaceState(null, "", url);
        });
    }
    selection.addEventListener("change", async () => {
        follow = false;
        try {
            await choose(selection.value);
            await show(view);
        } catch (error) {
            selection.value = translationKind;
            notice(error.message, true);
        }
    });
    for (const [panel, pane] of [[originalPanel, original], [translationPanel, translation]]) {
        for (const event of ["pointerdown", "focusin"]) {
            panel.addEventListener(event, () => { activePane = pane; });
        }
    }
    window.addEventListener("keydown", event => {
        if(document.querySelector("dialog[open]")) return;
        if(["PageDown","PageUp"].includes(event.key) && !event.target.matches("input,textarea,select")){
            event.preventDefault();
            $( (activePane===original?"pdf-":"zh-pdf-")+(event.key==="PageUp"?"prev":"next")).click();
        }
        if (event.ctrlKey && event.key === "f" && !$("tex-dialog").open) {
            event.preventDefault();
            activePane.focusSearch();
        }
    });

    async function refresh(mode) {
        const seq = ++refreshId;
        const next = await request(path + "/reading");
        if (seq !== refreshId || window.frameElement?.hidden) return;
        const before = latest();
        const pinned=historical(translationKind)?oldFile:info.files[translationKind];
        info = next;
        if (before !== latest()) {
            ++choiceId;
            if((view!=="original" || historical(translationKind)) && pinned && next.history.some(r=>r.version===pinned.version)){
                oldFile=pinned;
                translationKind="history-"+pinned.version;
                notice("新译文已生成，可在版本菜单中打开");
            }else if(!pinned || !next.files[translationKind]) translationKind=defaultKind();
            follow = false;
        }
        if (info.failed && !info.waiting) follow = false;
        await show(mode || view);
    }
    window.viewTranslation = () => refresh("compare").catch(e => notice(e.message,true));
    window.addEventListener("activate", () => refresh().catch(e=>notice(e.message,true)));
    let refreshing = false;
    window.visibleInterval(async () => {
        if (document.hidden || refreshing) return;
        refreshing = true;
        try { await refresh(); } catch (e) { notice(e.message,true); }
        finally { refreshing = false; }
    }, 5000);

    const preferred = link.get("version");
    if (preferred) {
        if(preferred==="draft" && link.get("latest") && info.history.some(r=>r.version===link.get("latest"))) await choose("history-"+link.get("latest"));
        else if (info.files[preferred] && preferred !== "original") translationKind = preferred;
        else if (historical(preferred) && info.history.some(row => "history-" + row.version === preferred)) {
            try { await choose(preferred); } catch { notice("历史译文不可用，已切回当前版本。",true); }
        }
    }
    const requested = link.get("read");
    const start = requested === "zh" || requested === "compare" ? "compare"
        : requested === "translation" ? "translation" : "original";
    await show(start, initialPage);
    return (page, locations) => show(view === "translation" ? "compare" : view, page, locations)
        .catch(error => notice(error.message, true));
}
