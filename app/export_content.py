"""Read one export snapshot and render its index, notes, and bilingual Markdown."""

import csv
import io
import json
import re
import unicodedata
from collections import Counter
from urllib.parse import urlsplit

from .db import fetch_one, fetch_dicts
from . import body_jobs, library
from .errors import RequestError, reject_if
from .model_client import model_error_data
from .organization import paper_organization
from .review_tasks import initial_results

CSV_HEADERS = ("题名", "作者", "年份", "分类", "标签", "笔记文件")
DOI_STATES = {"verified": "已核验 DOI", "pending": "待核验", "unconfirmed": "DOI 无法确认",
              "not_found": "Crossref 未找到 DOI", "failed": "DOI 核验失败", None: "原文未提供 DOI"}
WORK_STATES = {"running": "翻译中", "retry_wait": "等待重试", "interrupted": "翻译中断", "failed": "翻译失败"}
PARSE_REASONS = {"FORMULA_TRUNCATED": "公式疑似截断", "GLYPH_LOSS": "字形或上下标待核对",
                 "ORDER_UNCERTAIN": "阅读顺序待核对", "CONTINUATION_UNCERTAIN": "段落续接待核对", "TEXT_GAP": "文字层不足"}
TRANSLATION_REASONS = {"TERM_INCONSISTENT": "术语译法待核对", "MODEL_NEW_NUMBER": "译文含待核对的数值",
                       "MODEL_NOTATION_FORMAT": "已恢复原符号，请核对对应的译文",
                       "MODEL_NOTATION_CONTEXT": "变量与相邻术语可能错配",
                       "MODEL_CLAUSE_RETRY": "分句重试后请核对上下文衔接"}


def note_path(paper_id):
    return f"notes/paper-{paper_id:06d}.md"


def translation_path(paper_id, section_id):
    scope = "full" if section_id is None else f"section-{section_id:06d}"
    return f"translations/paper-{paper_id:06d}-{scope}.md"


def export_base(configured, current):
    value = (configured or current).rstrip("/")
    try:
        url = urlsplit(value)
        if (url.scheme in ("http", "https") and url.hostname in ("127.0.0.1", "localhost", "testserver")
                and not any((url.username, url.password, url.path, url.query, url.fragment)) and url.port != 0):
            return value
    except ValueError:
        pass
    raise RequestError(422, "INVALID_LOCAL_BASE_URL", "LOCAL_BASE_URL 应是本机工作台的 HTTP 地址。")


def selected_paper(db, paper_id):
    paper = library.find_paper(db, paper_id)
    reject_if(paper["version_state"] != "ready", 422, "PAPER_NOT_EXPORTABLE", "请先确认论文版本再导出。")
    return paper


def sections_for(db, paper_id):
    return fetch_dicts(db, "SELECT * FROM sections WHERE paper_id=? ORDER BY ordinal", (paper_id,))


def had_full_task(db, paper_id):
    return fetch_one(db, "SELECT 1 FROM jobs WHERE paper_id=? AND type=? AND json_extract(scope_json,'$.scope')='full' LIMIT 1",
                      (paper_id, body_jobs.BODY)) is not None


def has_text(row):
    return row["translation_state"] in {"ready", "needs_review"} and bool((row["text_zh"] or "").strip())


def options(db, paper_ids):
    result = []
    for paper_id in paper_ids:
        paper = selected_paper(db, paper_id)
        sections = sections_for(db, paper_id)
        counts = {row["section_id"]: row for row in db.execute(
            """SELECT u.section_id,count(*) AS total,sum(t.state IN ('ready','needs_review') AND length(trim(t.text_zh))>0) AS available
               FROM source_units u LEFT JOIN translations t ON t.unit_id=u.id WHERE u.paper_id=? AND u.kind='body' AND u.pdf_role IS NULL
               GROUP BY u.section_id""", (paper_id,))}

        def option(title, section_id, ids, allowed=True):
            parts = [counts[i] for i in ids if i in counts]
            total, available = sum(r["total"] for r in parts), sum(r["available"] or 0 for r in parts)
            return {"scope": "full" if section_id is None else "section", "section_id": section_id, "title": title,
                    "total": total, "available": available, "enabled": bool(available and allowed),
                    "reason": "尚无全文翻译任务" if available and not allowed else "暂无可用译文" if not available else None}

        full = option("全文", None, counts, had_full_task(db, paper_id))
        chapters = [option(s["title"], s["id"], body_jobs.section_closure(sections, s["id"])) for s in sections]
        result.append({"paper_id": paper_id, "title": paper["title"] or paper["original_name"], "scopes": [full, *chapters]})
    return result


def read_body(db, paper_id, include_history=False):
    units = [library.read_row(row) for row in db.execute(
        """SELECT u.id,u.section_id,u.ordinal,u.original_text,u.page_from,u.page_to,u.parse_state,u.issue_codes_json,
                  u.protected_spans_json,t.text_zh,t.state AS translation_state,coalesce(t.issue_codes_json,'[]') AS translation_issues_json,
                  coalesce(t.segments_json,'[]') AS translation_segments_json,t.error_code AS translation_error,
                  i.state AS work_state,i.error_code AS work_error,r.id AS revision_id,r.text_zh AS revised_text
           FROM source_units u LEFT JOIN translations t ON t.unit_id=u.id
           LEFT JOIN translation_revisions r ON r.id=(SELECT id FROM translation_revisions WHERE unit_id=u.id ORDER BY id DESC LIMIT 1)
           LEFT JOIN job_items i ON i.id=(SELECT id FROM job_items WHERE unit_id=u.id ORDER BY job_id DESC LIMIT 1)
           WHERE u.paper_id=? AND u.kind='body' AND u.pdf_role IS NULL ORDER BY u.ordinal""", (paper_id,))]
    for unit in units:
        revised = unit.pop("revised_text")
        if unit["revision_id"]:
            if include_history:
                from .revisions import versions
                unit["model_text_zh"] = unit["text_zh"]
                unit["revisions"] = versions(db, unit["id"])
            if unit["text_zh"] != revised:
                unit["translation_segments"] = []
                unit["text_zh"] = revised
    return units


def snapshot(db, request, base):
    papers, translations = {}, {}
    for paper_id in request.paper_ids:
        paper = selected_paper(db, paper_id)
        notes = initial_results(db, paper)
        links = library.citation_details(db, paper)
        abstract = fetch_one(db, "SELECT original_text,page_from,page_to,parse_state FROM source_units WHERE paper_id=? AND kind='abstract'",
                              (paper_id,))
        papers[str(paper_id)] = {
            "id": paper_id, "title": paper["title"] or paper["original_name"], "authors": json.loads(paper["authors_json"]),
            "title_zh": paper["title_zh"], "author_keywords_zh": json.loads(paper["author_keywords_zh_json"]),
            "year": paper["year"], "author_keywords": json.loads(paper["author_keywords_json"]), "abstract": dict(abstract) if abstract else None,
            **{k: notes[k] for k in ("abstract_translation", "abstract_source_status", "reading_notes")},
            **{k: links[k] for k in ("doi_url", "raw_doi", "verified_doi", "doi_state", "doi_error", "references")},
            **paper_organization(db, paper),
        }
        from . import note_edits
        note_edits.apply(papers[str(paper_id)], note_edits.current(db, paper_id))
    bodies = {}
    for selection in request.translations:
        paper_id, section_id = selection.paper_id, selection.section_id
        if paper_id not in bodies:
            bodies[paper_id] = (sections_for(db, paper_id), read_body(db, paper_id, request.include_revision_history))
        sections, units = bodies[paper_id]
        chapters = {s["id"]: s["title"] for s in sections}
        reject_if(section_id is None and not had_full_task(db, paper_id), 422, "NO_FULL_TRANSLATION", "该文献尚无全文翻译任务。")
        if section_id is not None:
            ids = set(body_jobs.section_closure(sections, section_id))
            units = [unit for unit in units if unit["section_id"] in ids]
        reject_if(not any(has_text(unit) for unit in units), 422, "NO_EXPORTABLE_TRANSLATION", "所选范围暂无可用译文。")
        path = translation_path(paper_id, section_id)
        translations[path] = {"paper_id": paper_id, "section_id": section_id, "scope_title": chapters.get(section_id, "全文"),
                              "chapters": chapters, "units": units}
    return {"base_url": base, "papers": papers, "translations": translations}


def md(text):
    return re.sub(r"([\\`*_{}\[\]()<>#+.!|>~=:\-&])", r"\\\1", str(text or ""))


def label(value):
    return md(" ".join(str(value or "").split()))


def pages(base, paper_id, first, last=None):
    if not first:
        return "PDF 文件页待核对"
    if not base:
        return f"PDF 文件第 {first}–{last} 页" if last and last != first else f"PDF 文件第 {first} 页"
    first_link = f"[PDF 文件第 {first} 页]({base}/papers/{paper_id}/pdf-view/{first})"
    if not last or last == first:
        return first_link
    return f"{first_link} 至 [第 {last} 页]({base}/papers/{paper_id}/pdf-view/{last})"


def listed(items):
    return "、".join(items)


def category_name(paper):
    return paper["category"]["name"] if paper["category"] else "未分类"


def tagged(paper):
    return listed(tag["name"] for tag in paper["tags"])


def csv_cell(value):
    if not isinstance(value, str):
        return value
    initial = unicodedata.normalize("NFKC", value).lstrip(" \t\r\n\ufeff")
    if value.startswith(("\t", "\r", "\n")) or initial[:1] in ("=", "+", "-", "@"):
        return "'" + value
    return value


def index_csv(papers):
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, quoting=csv.QUOTE_ALL)
    writer.writerow(CSV_HEADERS)
    for p in papers.values():
        row = (p["title"], listed(p["authors"]), p["year"], category_name(p), tagged(p), note_path(p["id"]))
        writer.writerow([csv_cell(value) for value in row])
    return buffer.getvalue().encode("utf-8-sig")


def note_item(item, base, paper_id):
    if not item or not item["text_zh"]:
        return ["尚无内容。", ""]
    out = [md(item["text_zh"]), ""]
    for evidence in item["evidence"]:
        place = pages(base, paper_id, evidence["page_from"], evidence["page_to"])
        section = f" · {label(evidence['section_title'])}" if evidence["section_title"] else ""
        out.append("- " + place + section)
        if evidence["quote"]:
            out.extend(("", *("> " + part for part in md(evidence["quote"]).splitlines())))
        out.append("")
    return out


def note(snap, paper):
    pid, base = paper["id"], snap["base_url"]
    out = [f"# {label(paper['title'])}", "", f"- 作者 · {label(listed(paper['authors'])) or '原文未提供'}",
           f"- 年份 · {paper['year'] or '原文未提供'}", f"- {pages(base, pid, 1)}"]
    if paper.get("title_zh"):
        out.append(f"- 中文标题 · {label(paper['title_zh'])}")
    if paper["raw_doi"]:
        out.append(f"- 原文 DOI · {label(paper['raw_doi'])} · {DOI_STATES[paper['doi_state']]}")
    if paper["doi_url"]:
        out.append(f"- [打开已核验 DOI]({paper['doi_url']})")
    abstract, translation = paper["abstract"], paper["abstract_translation"]
    out.extend(("", "## 作者摘要原文", ""))
    if abstract:
        out.append(md(abstract["original_text"]))
        if abstract["page_from"]:
            out.extend(("", pages(base, pid, abstract["page_from"], abstract["page_to"])))
    else:
        out.append("尚未从 PDF 提取到摘要。")
    out.extend(("", "## 中文摘要译文", ""))
    if translation and translation["text_zh"]:
        out.append(md(translation["text_zh"]))
    elif abstract:
        error = model_error_data(translation["error_code"]) if translation else None
        out.append(error["message"] if error else "尚无可用译文。")
    else:
        out.append("尚无可用译文。")
    out.extend(("", f"- 作者关键词 · {label(listed(paper['author_keywords'])) or '原文未提供'}"))
    if paper.get("author_keywords_zh"):
        out.append(f"- 作者关键词译文 · {label(listed(paper['author_keywords_zh']))}")
    for group in paper.get("research", {}).get("links", []):
        role = "核心" if group["role"] == "core" else "关联"
        out.append(f"- {role} · " + label(" / ".join(group["path"])))
        if group["labels"]:
            out.append("  - 细分词 · " + label("、".join(group["labels"])))
    out.extend((f"- 主分类 · {label(category_name(paper))}", f"- 标签 · {label(tagged(paper)) or '暂无标签'}", "", "## AI 阅读笔记", ""))
    items = paper["reading_notes"]["items"] if paper["reading_notes"] else {}
    for depth, name, component in ((3, "研究问题", "question"), (3, "研究方法", "method"), (3, "主要结果与作者主张的贡献", None),
                                   (4, "主要结果", "results"), (4, "作者主张的贡献", "contribution")):
        out.extend((f"{'#' * depth} {name}", ""))
        if component:
            out.extend(note_item(items.get(component), base, pid))
    out.extend(("## 参考文献", ""))
    if not paper["references"]:
        out.extend(("暂无提取到的引文。", ""))
    for ref in paper["references"]:
        raw = label(ref["raw_citation"])
        out.extend((f"- {raw}" if ref["original_number"] else f"- {ref['ordinal']} · {raw}", ""))
        status = [DOI_STATES[ref["doi_state"]]]
        if ref.get("bibliography_source")=="crossref":
            status.append("Crossref 补充")
        for alias in ref.get("aliases",[]):
            status.append(md(("Crossref" if alias["bibliography_source"]=="crossref" else "原 PDF") +
                             " · " + str(alias["original_number"] or alias["ordinal"]) + " " + alias["raw_citation"]))
        if ref["doi_state"] == "verified" and ref["doi_source"] == "datacite_arxiv":
            status.append("DataCite")
        if ref["parse_state"] == "needs_review":
            status.append("引文解析待核对")
        if ref["doi_error"]:
            status.append(md(ref["doi_error"]["message"]))
        if ref["locations"]:
            status.append(pages(base, pid, ref["locations"][0]["page"], ref["locations"][-1]["page"]))
        target = ref["target_paper_id"]
        if str(target) in snap["papers"]:
            status.append(f"[被引论文 · {label(snap['papers'][str(target)]['title'])}](./{note_path(target).split('/')[-1]})")
        elif ref["doi_url"]:
            status.append(f"[打开已核验 DOI]({ref['doi_url']})")
        elif target:
            status.append(f"库内被引论文 · {label(ref['target_title'] or f'论文 {target}')}")
        elif ref["match_state"] == "ambiguous":
            status.append("库内有多个候选版本")
        out.extend((f"  {' · '.join(status)}", ""))
    files = [(path, scope) for path, scope in snap["translations"].items() if scope["paper_id"] == pid]
    if files:
        out.extend(("## 中英对照", ""))
        out.extend(f"- [{label(scope['scope_title'])}](../{path})" for path, scope in files)
    return "\n".join(out) + "\n"


def missing_reason(unit):
    if unit["translation_state"] == "blocked_by_source" or not unit["original_text"].strip():
        return "原文文字不足，无法翻译。"
    state = unit["work_state"] or unit["translation_state"]
    error = model_error_data(unit["translation_error"] or unit["work_error"])
    return WORK_STATES.get(state, "尚未翻译") + "。" + (error["message"] if error else "")


def rendered_translation(unit):
    spans = unit["translation_segments"] or []
    if not spans:
        return md(unit["text_zh"])
    parts = []
    for span in spans:
        text = md(span["text"])
        script = span["script"]
        parts.append(f"<{script}>{text}</{script}>" if script in ("sub", "sup") else text)
    return "".join(parts)


def full_body_markdown(document, title):
    complete = document["available"] == document["total"]
    out = [f"# {label(title)} · {'正文译文' if complete else '部分正文译文'}", ""]
    headings = {}
    for section in document["sections"]:
        parent_depth = headings.get(section["parent_id"], (1, ""))[0]
        headings[section["id"]] = (min(6, parent_depth + 1), section["title"])
    current = None
    for unit in document["items"]:
        if unit["section_id"] != current:
            current = unit["section_id"]
            depth, heading = headings.get(current, (2, "正文"))
            out.extend((f"{'#' * depth} {label(heading)}", ""))
        translation = unit["translation"]
        if translation["text_zh"]:
            out.extend((rendered_translation({"text_zh": translation["text_zh"],
                                              "translation_segments": translation["segments"]}), ""))
        else:
            out.extend((f"> 此处暂无译文 · PDF 文件第 {unit['page_from']} 页", ""))
        if unit["parse_state"] == "needs_review" or translation["state"] == "needs_review":
            out.extend((f"> 请对照原文 · PDF 文件第 {unit['page_from']} 页", ""))
    return "\n".join(out)


def bilingual(snap, scope):
    units, pid, base = scope["units"], scope["paper_id"], snap["base_url"]
    counts = Counter("missing" if not has_text(u) else "review" if u["translation_state"] == "needs_review" else "ready" for u in units)
    title = snap["papers"][str(pid)]["title"]
    marker = "（部分译文）" if counts["missing"] else ""
    page_range = pages(base, pid, min(u["page_from"] for u in units), max(u["page_to"] for u in units))
    out = [f"# {label(title)} · {label(scope['scope_title'])}{marker}", "", f"范围 · {page_range}", "",
           f"覆盖 · 已有译文 {counts['ready'] + counts['review']}/{len(units)} 段 · 译文待核对 {counts['review']} 段 · 缺失 {counts['missing']} 段",
           "", f"[返回阅读笔记](../{note_path(pid)})", ""]
    current = None
    for u in units:
        if u["section_id"] != current:
            current = u["section_id"]
            out.extend((f"## {label(scope['chapters'][str(current)])}", ""))
        place = pages(base, pid, u["page_from"], u["page_to"])
        out.extend((f"### P{u['ordinal']:04d} · {place}", "", "**原文**", "", md(u["original_text"]) or "文字层未提取到文字。", ""))
        if u["parse_state"] == "needs_review":
            reasons = listed(PARSE_REASONS.get(code, "提取位置待核对") for code in u["issue_codes"])
            out.extend((f"原文解析待核对{f' · {reasons}' if reasons else ''}。", ""))
        out.extend(("**中文译文**", ""))
        if has_text(u):
            if u.get("revision_id"):
                out.extend(("当前版本 · 人工校订", ""))
            if any(span["kind"] == "display_formula" for span in u["protected_spans"]):
                out.extend((f"沿用原文公式和编号，可在{place}核对。", ""))
            out.extend((rendered_translation(u), ""))
            if u.get("revisions"):
                out.extend(("**模型原译**", "", md(u["model_text_zh"]), "", "**校订记录**", ""))
                names = {"manual": "人工校订", "restored": "恢复旧版本", "archive": "从验收记录导入"}
                for revision in reversed(u["revisions"]):
                    out.extend((f"- 版本 {revision['id']} · {revision['created_at']} · {names[revision['source']]}",
                                "", md(revision["text_zh"]), ""))
            if u["translation_state"] == "needs_review":
                reasons = listed(TRANSLATION_REASONS[code] for code in u["translation_issues"] if code in TRANSLATION_REASONS)
                out.extend((f"译文待核对{f' · {reasons}' if reasons else ''}。", ""))
        else:
            out.extend((f"**缺少译文** · {md(missing_reason(u))}", ""))
    return "\n".join(out) + "\n"


def render(snap, file):
    if file["kind"] == "index":
        return index_csv(snap["papers"])
    if file["kind"] == "note":
        return note(snap, snap["papers"][str(file["paper_id"])]).encode("utf-8")
    return bilingual(snap, snap["translations"][file["path"]]).encode("utf-8")
