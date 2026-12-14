import json

from . import body_jobs, citations, citation_text, collections, crossref, topic_cache, workspace_status

from . import ref_audit, note_edits
from .db import connect, fetch_all, fetch_one, scalar
from .errors import RequestError, reject_if
from .model_client import model_error_data
from .organization import page_organization, paper_organization
from .review_tasks import ACTIVE, RETRYABLE, initial_results, page_review_statuses

# The reader ignores snapshots that are not exported PDF versions.
VISUAL_PDF_LABEL = "(label LIKE '%初稿' OR label LIKE '%草稿' OR label LIKE '%终稿')"


def read_row(row):
    values = dict(row)
    return {
        key.removesuffix("_json"): json.loads(value) if key.endswith("_json") else value
        for key, value in values.items()
    }


def find_paper(db, paper_id):
    paper = fetch_one(db, "SELECT * FROM papers WHERE id=? AND storage_state='ready' AND version_state<>'withdrawn'",
                       (paper_id,))
    reject_if(paper is None, 404, "PAPER_NOT_FOUND", "找不到该论文。")
    return paper


def list_papers(root, limit=50, offset=0, category_id=None, tag_ids=(), query="", archived=False, title="", author="",
                *, research_filter='', collection_id=None, translation_state=None, tex_state=None, sort="newest", anchor_id=None, workspace=False,
                ids_only=False):
    filters = ["p.storage_state='ready'", "p.version_state='ready'",
               "p.archived_at IS NOT NULL" if archived else "p.archived_at IS NULL"]
    parameters = []
    if query := query.strip():
        filters.append("""(instr(casefold(coalesce(p.title,p.original_name)),?)>0 OR instr(casefold(coalesce(p.title_zh,'')),?)>0 OR
                          EXISTS(SELECT 1 FROM json_each(p.authors_json) WHERE instr(casefold(value),?)>0))""")
        parameters.extend([query.casefold()] * 3)
    if title := title.strip():
        filters.append("(instr(casefold(coalesce(p.title,p.original_name)),?)>0 OR instr(casefold(coalesce(p.title_zh,'')),?)>0)")
        parameters.extend([title.casefold()] * 2)
    if author := author.strip():
        filters.append("EXISTS(SELECT 1 FROM json_each(p.authors_json) WHERE instr(casefold(value),?)>0)")
        parameters.append(author.casefold())
    if category_id == "uncategorized":
        filters.append("p.id IN (SELECT paper FROM research_state WHERE mode NOT IN ('legacy','manual'))")
    elif category_id is not None:
        try:
            category_id = int(category_id)
        except (ValueError, TypeError):
            category_id = 0
        reject_if(not 1 <= category_id <= 2 ** 63 - 1, 422, "INVALID_CATEGORY", "请指定主题或未分类。")
        filters.append("p.category_id=? AND p.id IN (SELECT paper FROM research_state WHERE mode='legacy')")
        parameters.append(category_id)
    tag_ids = sorted(set(tag_ids))
    if any(not 1 <= tag_id <= 2 ** 63 - 1 for tag_id in tag_ids) or len(tag_ids) > 30:
        raise RequestError(422, "INVALID_TAGS", "请选择有效标签。")
    for tag_id in tag_ids:
        filters.append("EXISTS(SELECT 1 FROM paper_tags pt WHERE pt.paper_id=p.id AND pt.tag_id=?)")
        parameters.append(tag_id)
    if collection_id is not None:
        filters.append("""EXISTS(SELECT 1 FROM collection_papers cp JOIN branch b ON b.id=cp.collection_id
                                 WHERE cp.paper_id=p.id)""")
    prefix = collections.SUBTREE + " " if collection_id is not None else ""
    if collection_id is not None:
        parameters.insert(0, collection_id)
    tex_status = "coalesce((SELECT state FROM tex_tasks WHERE paper_id=p.id),'not_started')"
    readable = f"""(EXISTS(SELECT 1 FROM tex_tasks WHERE paper_id=p.id AND
                            (coalesce(readable_version,published_version) IS NOT NULL OR
                             (draft_version IS NOT NULL AND has_pdf(id,draft_version))))
                    OR has_pdf(p.id, (SELECT version FROM visual_versions
                        WHERE paper=p.id AND {VISUAL_PDF_LABEL} ORDER BY rowid DESC LIMIT 1)))"""
    if tex_state in {"available", "unavailable"}:
        filters.append(readable if tex_state == "available" else "NOT " + readable)
    elif tex_state:
        filters.append(f"{tex_status}=?")
        parameters.append(tex_state)
    scope_filters,scope_args=filters.copy(),parameters.copy()
    if research_filter:
        from .research import filter_sql
        try:
            scope=json.loads(research_filter)
            scope.pop("topics",None)
            filter_sql(json.dumps(scope),scope_filters,scope_args)
        except (ValueError,TypeError,AttributeError):
            raise RequestError(422,"INVALID_FILTER","请核对筛选条件。") from None
        filter_sql(research_filter, filters, parameters)
    where = " AND ".join(filters)
    order = {
        "newest": "p.created_at DESC,p.id DESC",
        "oldest": "p.created_at ASC,p.id ASC",
        "title": "casefold(coalesce(nullif(p.title_zh,''),nullif(p.title,''),p.original_name)),p.id",
    }[sort]
    select = f"""{prefix}SELECT p.id,p.original_name,p.title,p.title_zh,p.authors_json,p.year,p.page_count,
                   p.parse_state,p.created_at,p.author_keywords_json,p.author_keywords_zh_json,
                   p.category_id,p.category_source,p.category_confirmed,p.tags_confirmed,p.organization_version,p.archived_at,
                   {tex_status} AS tex_state, {readable} AS has_translation
                 FROM papers p WHERE {where} ORDER BY {order}"""
    # Filesystem-backed legacy PDFs and relative dates can change without a DB commit.
    cacheable = (workspace and not ids_only and tex_state not in {"available", "unavailable"}
                 and not any("localtime" in clause for clause in scope_filters))
    generation = topic_cache.snapshot(root) if cacheable else None
    with connect(root, transaction="deferred") as db:
        if collection_id is not None:
            collections.require(db, collection_id)
        def has_pdf(task_id, version):
            if not isinstance(version, str) or len(version) != 32 or any(c not in "0123456789abcdef" for c in version):
                return False
            path = root / "tex-artifacts" / str(task_id) / version / "translation.pdf"
            try:
                return path.is_file() and path.stat().st_size > 0
            except OSError:
                return False

        db.create_function("has_pdf", 2, has_pdf)
        db.create_function("casefold", 1, lambda value: str(value).casefold(), deterministic=True)
        translations = {}
        if translation_state:
            candidates = fetch_all(db, select, parameters)
            if translation_state:
                translations = workspace_status.summaries(db, candidates)
                candidates = [row for row in candidates if translations[row["id"]]["state"] == translation_state]
            total = len(candidates)
            if anchor_id:
                position = next((index for index, row in enumerate(candidates) if row["id"] == anchor_id), None)
                if position is not None:
                    offset = position // limit * limit
            if workspace and offset >= total:
                offset = max(0, (total - 1) // limit * limit)
            rows = candidates[offset:offset + limit]
        else:
            if anchor_id:
                # Rank only IDs, with the exact same tie-breaker as the page.
                # The optional collection CTE has the first bind parameter.
                rank_sql = f"""{prefix}SELECT count(*),max(CASE WHEN id=? THEN rank END)
                    FROM (SELECT p.id,row_number() OVER (ORDER BY {order})-1 AS rank
                          FROM papers p WHERE {where})"""
                bindings = parameters.copy()
                bindings.insert(int(collection_id is not None), anchor_id)
                total, position = fetch_one(db, rank_sql, bindings)
                if position is not None:
                    offset = position // limit * limit
            else:
                total = scalar(db, f"{prefix}SELECT count(*) FROM papers p WHERE {where}", parameters)
            if workspace and offset >= total:
                offset = max(0, (total - 1) // limit * limit)
            rows = fetch_all(db, select + " LIMIT ? OFFSET ?", (*parameters, limit, offset))
        if ids_only:
            return {"ids":[row["id"] for row in rows],"total":total}
        if workspace and not translations:
            translations = workspace_status.summaries(db, rows)
        from .research import summaries, topic_counts
        research_page = summaries(db,rows)
        organization_page = page_organization(db, rows)
        review_page = page_review_statuses(db, rows)
        items = []
        for row in rows:
            statuses = review_page.get(row["id"], set())
            review = "processing" if statuses & ACTIVE else "needs_attention" if statuses & RETRYABLE else (
                "finished" if statuses else "not_started"
            )
            metadata = paper_organization(db, row, research_page[row["id"]], page=organization_page)
            item = read_row(row) | metadata | {"review_state": review}
            item.pop("author_keywords")
            item.pop("author_keywords_zh")
            if workspace:
                item["translation"] = translations[row["id"]]
            items.append(item)
        result = {"items": items, "total": total}
        if workspace:
            scope_query=f"{prefix}SELECT p.id FROM papers p WHERE {' AND '.join(scope_filters)}"
            if translation_state:
                candidates=fetch_all(db, scope_query.replace("SELECT p.id FROM papers p", "SELECT p.* FROM papers p",1),scope_args)
                statuses=workspace_status.summaries(db,candidates)
                scope_query="SELECT value FROM json_each(?)"
                scope_args=[json.dumps([k for k,v in statuses.items() if v["state"]==translation_state])]
            result["topic_counts"] = topic_cache.counts(
                root, generation, scope_query, scope_args, lambda: topic_counts(db, scope_query, scope_args),
            )
        return result | {"offset": offset} if workspace else result


def workspace_detail(root, paper_id):
    with connect(root, transaction="deferred") as db:
        paper = find_paper(db, paper_id)
        reject_if(paper["version_state"] != "ready", 404, "PAPER_NOT_FOUND", "找不到该论文。")
        abstract = fetch_one(db, """SELECT coalesce(r.text_zh,t.text_zh) AS text_zh,t.state
                                FROM source_units u LEFT JOIN translations t ON t.unit_id=u.id
                                LEFT JOIN translation_revisions r ON r.id=(SELECT id FROM translation_revisions
                                                                      WHERE unit_id=u.id ORDER BY id DESC LIMIT 1)
                                WHERE u.paper_id=? AND u.kind='abstract'""", (paper_id,))
        edited = note_edits.current(db, paper_id)["fields"]
        if "abstract_zh" in edited:
            abstract = {"text_zh": edited["abstract_zh"], "state": "ready"}
        fields = {field: paper[field] for field in ("id", "title", "title_zh", "original_name", "year", "archived_at")}
        tex = fetch_one(db, "SELECT state FROM tex_tasks WHERE paper_id=?", (paper_id,))
        from .research_review import historical_suggestions, pending
        return fields | _doi_fields(paper) | paper_organization(db, paper) | {
            "suggestions":pending(db,paper_id),
            "suggestion_history":historical_suggestions(db,paper_id),
            "authors": json.loads(paper["authors_json"]),
            "abstract_translation": dict(abstract) if abstract and abstract["text_zh"] else None,
            "abstract_source_status": json.loads(paper["field_states_json"]).get("abstract", "missing"),
            "collections": collections.direct_options(db, [paper_id]),
            "translation": workspace_status.summaries(db, [paper])[paper_id],
            "tex_state": tex["state"] if tex else "not_started",
        }


def archive_paper(root, paper_id, archived):
    with connect(root, transaction="immediate") as db:
        find_paper(db, paper_id)
        result = fetch_one(db, """UPDATE papers SET archived_at=CASE WHEN ? THEN
                            coalesce(archived_at,strftime('%Y-%m-%dT%H:%M:%fZ','now')) ELSE NULL END
                            WHERE id=? RETURNING archived_at""", (archived, paper_id))
        return {"id": paper_id, "archived_at": result["archived_at"]}


def detail(root, paper_id):
    with connect(root) as db:
        stored = find_paper(db, paper_id)
        paper = read_row(stored) | paper_organization(db, stored) | initial_results(db, stored)
        paper["notes_authorized"] = bool(scalar(db, "SELECT outbound & 2 FROM research_state WHERE paper=?", (paper_id,)))
        paper["note_edits"] = note_edits.current(db, paper_id)
        paper.pop("pdf_relpath")
        paper.pop("storage_state")
        paper["sections"] = [read_row(row) for row in db.execute(
            "SELECT * FROM sections WHERE paper_id=? ORDER BY ordinal", (paper_id,))]
        abstract = fetch_one(db, "SELECT * FROM source_units WHERE paper_id=? AND kind='abstract'", (paper_id,))
        paper["abstract"] = read_row(abstract) if abstract else None
        paper.update(citation_details(db, stored))
        if stored["version_state"] == "awaiting_decision":
            paper["decision_batch_id"] = citations.original_file(db, paper_id)["batch_id"]
        for internal in ("citations_prepared", "doi_metadata", "doi_key", "title_key", "first_author_key"):
            paper.pop(internal)
        return paper


def citation_details(db, paper):
    refs = ref_audit.effective(db, paper["id"])
    if refs is None:
        refs = db.execute(
        """SELECT r.*,p.title AS target_title FROM paper_references r LEFT JOIN papers p ON p.id=r.target_paper_id
           WHERE r.source_paper_id=? ORDER BY r.ordinal""", (paper["id"],))
    job = citations.active_doi(db, paper["id"])
    return _doi_fields(paper) | {"references": [
        read_row(ref) | _doi_fields(ref) | {
            "citation_parts": citation_text.citation_parts(ref["raw_citation"], ref["doi_state"])
        }
        for ref in refs],
                                 "doi_job": citations.job_payload(db, job) if job else None}


def _doi_fields(row):
    return {"raw_doi": row["raw_doi"], "doi_state": row["doi_state"], "verified_doi": row["verified_doi"],
            "doi_source": row["doi_source"], "doi_checked_at": row["doi_checked_at"],
            "doi_error": crossref.error_data(row["doi_error_code"]),
            "doi_url": citation_text.doi_url(row["doi_state"], row["verified_doi"])}


def references(root, paper_id):
    with connect(root) as db:
        paper = find_paper(db, paper_id)
        return citation_details(db, paper) | {"id": paper_id, "version_state": paper["version_state"]}


def review_detail(root, paper_id):
    with connect(root) as db:
        paper = find_paper(db, paper_id)
        return initial_results(db, paper) | paper_organization(db, paper) | {"version_state": paper["version_state"]}


def body(root, paper_id, section_id=None, limit=100, offset=0, include_pdf=False):
    with connect(root, transaction="deferred") as db:
        paper = find_paper(db, paper_id)
        sections = [read_row(row) for row in db.execute(
            "SELECT * FROM sections WHERE paper_id=? ORDER BY ordinal", (paper_id,))]
        filters = "WHERE u.paper_id=? AND u.kind='body' AND (u.pdf_role IS NULL"
        if include_pdf:
            filters += """ OR u.id IN (SELECT json_extract(value,'$.id') FROM chinese_pdfs cp,
                           json_each(cp.layout_json,'$.placements') WHERE cp.paper_id=u.paper_id)"""
        filters += ")"
        parameters = [paper_id]
        if section_id is not None:
            descendants = body_jobs.section_closure(sections, section_id)
            filters += " AND u.section_id IN (" + ",".join("?" for _ in descendants) + ")"
            parameters.extend(descendants)
        summary = fetch_all(db,
            f"""SELECT u.id,u.page_from,u.page_to,u.parse_state,t.state AS translation_state,
                       length(trim(coalesce(t.text_zh,'')))>0 AS translated,
                       t.error_code AS translation_error,i.state AS work_state,i.error_code AS work_error,
                       i.reused,j.id AS job_id,coalesce(nullif(j.control,''),j.status) AS job_status,
                       j.scope_json,j.translation_agent_id
                FROM source_units u LEFT JOIN translations t ON t.unit_id=u.id
                LEFT JOIN job_items i ON i.id=(SELECT id FROM job_items
                                              WHERE unit_id=u.id ORDER BY job_id DESC LIMIT 1)
                LEFT JOIN jobs j ON j.id=i.job_id {filters} ORDER BY u.ordinal""", parameters)
        rows = db.execute(
            f"""SELECT u.*,t.text_zh,t.issue_codes_json AS translation_issues,t.segments_json AS translation_segments,
                t.updated_at AS translation_updated,t.model_name AS translation_model,
                r.id AS revision_id,r.text_zh AS revised_text FROM source_units u
                LEFT JOIN translations t ON t.unit_id=u.id
                LEFT JOIN translation_revisions r ON r.id=(SELECT id FROM translation_revisions
                    WHERE unit_id=u.id ORDER BY id DESC LIMIT 1) {filters} ORDER BY u.ordinal LIMIT ? OFFSET ?""",
            (*parameters, limit, offset))
        state_by_id = {row["id"]: row for row in summary}
        items = []
        for row in rows:
            unit = read_row(row)
            model_text = unit.pop("text_zh")
            revision_id = unit.pop("revision_id")
            revised = unit.pop("revised_text")
            segments = json.loads(unit.pop("translation_segments") or "[]")
            status = state_by_id[unit["id"]]
            active_state = status["work_state"] if status["job_status"] in body_jobs.ACTIVE else None
            unit["translation"] = {
                "state": status["translation_state"] or "not_started",
                "work_state": active_state or status["work_state"],
                "text_zh": revised if revision_id else model_text, "updated_at": unit.pop("translation_updated"),
                "revision_id": revision_id or 0,
                "model_name": unit.pop("translation_model"),
                "issue_codes": json.loads(unit.pop("translation_issues") or "[]"),
                "segments": segments if not revision_id or revised == model_text else [],
                "error": model_error_data(status["work_error"] if active_state else
                                          status["translation_error"] or status["work_error"]),
            }
            items.append(unit)
        counts = []
        retry_targets = {}
        for unit in summary:
            saved = unit["translation_state"]
            work = unit["work_state"]
            if saved in body_jobs.ACCEPTED:
                counts.append((body_jobs.item_status(saved), bool(unit["reused"])))
                continue
            counts.append((work or ("failed" if saved == "failed" else "pending"), False))
            job_status = unit["job_status"]
            recover = job_status == "interrupted" and work in body_jobs.RECOVERABLE
            failure = job_status in ("partial", "failed") and work == "failed"
            if (recover or failure) and unit["translation_agent_id"] is None:
                job_id = unit["job_id"]
                target = retry_targets.setdefault(job_id, {
                    "job_id": job_id, "mode": "unfinished" if recover else "failed", "count": 0,
                    "scope": json.loads(unit["scope_json"]),
                })
                target["count"] += 1
        scope = {"scope": "section" if section_id is not None else "full", "section_id": section_id}
        if summary:
            scope["page_from"] = min(unit["page_from"] for unit in summary)
            scope["page_to"] = max(unit["page_to"] for unit in summary)
        active = body_jobs.active_job(db, paper_id) if paper["version_state"] == "ready" else None
        return {
            "scope": scope, "sections": sections, "items": items, "total": len(summary),
            "available": sum(unit["translated"] for unit in summary),
            "progress": body_jobs.progress_for(counts),
            "parse_progress": {"needs_review": sum(unit["parse_state"] == "needs_review" for unit in summary)},
            "active_job": body_jobs.job_payload(db, active) if active else None,
            "read_only": paper["version_state"] != "ready",
            "retry_targets": sorted(retry_targets.values(), key=lambda task: task["job_id"], reverse=True),
        }


def pdf_location(root, paper_id, page_no=None):
    with connect(root) as db:
        paper = find_paper(db, paper_id)
    reject_if(page_no is not None and not 1 <= page_no <= paper["page_count"], 404, "PAGE_NOT_FOUND", "PDF 没有该文件页。")
    path = root / paper["pdf_relpath"]
    reject_if(not path.is_file(), 404, "PDF_MISSING", "本机原 PDF 缺失。")
    return paper, path


def formula_location(root, paper_id, unit_id, index):
    with connect(root) as db:
        find_paper(db, paper_id)
        unit = fetch_one(db, "SELECT protected_spans_json FROM source_units WHERE paper_id=? AND id=?",
                          (paper_id, unit_id))
    spans = [] if unit is None else [span for span in json.loads(unit[0]) if span["kind"] == "display_formula"]
    reject_if(not 0 <= index < len(spans), 404, "FORMULA_NOT_FOUND", "找不到该公式的原文位置。")
    return spans[index]
