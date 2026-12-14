import json
import logging
import sqlite3
import subprocess
from contextlib import asynccontextmanager
from logging.handlers import RotatingFileHandler
from threading import Lock
from typing import Literal
from urllib.parse import urlencode
from uuid import uuid4

from fastapi import FastAPI, Header, Path, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import agent_tasks, bibliography, body_jobs, citations, collections, export_content, exports, library, organization, revisions, tex_routes, translation_controls
from .config import ROOT, Settings
from . import ref_audit, pdf_reading
from .db import connect, initialize, fetch_one, execute_once
from .errors import RequestError, reject_if
from .imports import LIMIT, LOG, ImportWorker, accept_upload, batch_status, error_data, retry, run_pdf
from .model_connections import ModelConnections
from .review_tasks import ReviewWorker, begin_review, enqueue_review, job_summary, retry_review
from .tex_worker import TexWorker
from .topic_cache import observe_library
from .worker_lifecycle import instance_lock, stop_workers

API = "/api/v1"


class RetryInput(BaseModel):
    mode: str
    file: str | None = Field(default=None, max_length=200)


class DuplicateDecision(BaseModel):
    decision: Literal["keep_separate", "skip"]


class ArchiveInput(BaseModel):
    archived: bool


class RevisionInput(BaseModel):
    expected: int = Field(ge=0)
    text_zh: str | None = Field(default=None, max_length=24000)
    restore_id: int | None = Field(default=None, ge=0)


def create_app(settings=None, model_transport=None, crossref_transport=None, desktop=False, model_connections=None):
    settings = settings or Settings.load()
    root = settings.data_dir
    templates = Jinja2Templates(directory=ROOT / "app/templates", context_processors=[lambda _: {"desktop_mode": desktop}])
    images = Lock()
    catalog = model_connections if model_connections is not None else ModelConnections(settings=settings)

    def require_legacy_body():
        translation_controls.require_legacy_body(desktop)

    @asynccontextmanager
    async def lifespan(app):
        with instance_lock(root), observe_library(root):
            initialize(root)
            app.state.visual.recover()
            handler = RotatingFileHandler(root / "logs/workbench.log", maxBytes=1024 * 1024, backupCount=2, encoding="utf-8")
            handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
            LOG.setLevel(logging.INFO)
            LOG.addHandler(handler)
            LOG.propagate = False
            worker = ImportWorker(settings)
            reviewer = ReviewWorker(settings, model_transport, retire_body=desktop, catalog=catalog)
            verifier = citations.CitationWorker(settings, crossref_transport)
            exporter = exports.ExportWorker(root)
            audit = ref_audit.Worker(settings, reviewer.model, verifier, catalog=catalog)
            agents = agent_tasks.AgentWorker(root, reviewer, verifier)
            if desktop:
                reviewer.fill_metadata = agents.fill_metadata
            tex = TexWorker(settings, catalog, model_transport)
            def use_primary(updated):
                nonlocal settings
                settings = updated
                reviewer.model.settings = updated
                reviewer.model_name = updated.model_name
                verifier.settings = updated
                audit.settings = updated

            app.state.use_primary = use_primary
            app.state.worker = worker
            app.state.reviewer = reviewer
            app.state.exporter = exporter
            app.state.tex = tex
            analysis = None
            try:
                await run_in_threadpool(exporter.start)
                verifier.start()
                worker.start()
                reviewer.start()
                audit.start()
                agents.start()
                tex.start()
                LOG.info("event=started")
                import asyncio
                from .research_review import background
                from .research_model import Gateway
                gateway=Gateway(root,catalog,settings,reviewer.model)
                if desktop and getattr(catalog,"profile",None):
                    from .research_tariffs import load
                    load(catalog.profile,gateway)
                gateway.recover()
                app.state.research_model=gateway
                analysis=asyncio.create_task(background(root,gateway))
                gateway.auto.worker=analysis
                yield
            finally:
                try:
                    await app.state.visual.close()
                    await stop_workers(analysis, worker, exporter, tex, agents, audit, verifier, reviewer)
                finally:
                    LOG.removeHandler(handler)
                    handler.close()

    app = FastAPI(title="文献工作台", lifespan=lifespan)
    from . import research
    research.mount(app, root, API)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])
    app.mount("/static", StaticFiles(directory=ROOT / "app/static"), name="static")

    @app.middleware("http")
    async def same_origin(request, call_next):
        if request.method in {"POST", "PATCH", "PUT", "DELETE"}:
            origin = request.headers.get("origin")
            expected = f"{request.url.scheme}://{request.url.netloc}"
            if (origin is not None and origin != expected) or request.headers.get("sec-fetch-site") == "cross-site":
                return JSONResponse(status_code=403, content={
                    "error": {"code": "ORIGIN_REJECTED", "message": "请在本机工作台页面提交。", "retryable": False},
                })
        response = await call_next(request)
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.exception_handler(RequestError)
    def request_error(request, exc):
        if request.url.path.startswith(API):
            return JSONResponse({"error": exc.error}, status_code=exc.status)
        return templates.TemplateResponse(request, "error.html", {"message": exc.error["message"]}, status_code=exc.status)

    @app.exception_handler(RequestValidationError)
    def validation_error(request, exc):
        return JSONResponse({"error": {"code": "INVALID_INPUT", "message": "提交参数或范围无效。", "retryable": False}},
                            status_code=422)

    @app.exception_handler(sqlite3.Error)
    def database_error(request, exc):
        LOG.error("event=database_request_failed")
        return JSONResponse({"error": {"code": "STORAGE_UNAVAILABLE", "message": "本机数据库暂时不可用。", "retryable": True}},
                            status_code=503)

    @app.get("/")
    def home():
        return RedirectResponse("/papers", status_code=302)

    @app.get("/papers")
    def papers_page(request: Request, offset: int = Query(0, ge=0), category_id: str | None = None,
                    tag_id: list[int] | None = Query(None), classic: bool = False):
        if desktop and not classic:
            return RedirectResponse("/desktop", status_code=302)
        category_id = category_id or None
        tag_ids = set(tag_id or [])
        papers = library.list_papers(root, offset=offset, category_id=category_id, tag_ids=tag_ids)
        with connect(root) as db:
            categories = organization.categories(db, include_inactive=True)
            tags = organization.tags(db)
        params = [("tag_id", tag) for tag in sorted(tag_ids)]
        if category_id is not None:
            params.insert(0, ("category_id", category_id))
        return templates.TemplateResponse(request, "papers.html", {
            "papers": papers, "offset": offset, "categories": categories, "tags": tags,
            "category_id": category_id, "tag_ids": tag_ids, "filter_query": urlencode(params),
        })

    @app.get("/categories")
    def category_page(request: Request):
        with connect(root) as db:
            categories = organization.categories(db, include_inactive=True)
        return templates.TemplateResponse(request, "categories.html", {"categories": categories})

    @app.get("/exports")
    def exports_page(request: Request):
        return templates.TemplateResponse(request, "exports.html", {"records": exports.recent(root)})

    @app.get("/exports/{export_id}")
    def export_page(request: Request, export_id: int):
        return templates.TemplateResponse(request, "export.html", {"result": exports.status(root, export_id)})

    @app.get("/exports/{export_id}/fragment")
    def export_fragment(request: Request, export_id: int):
        return templates.TemplateResponse(request, "export_status.html", {"result": exports.status(root, export_id)})

    @app.get("/import")
    def import_page(request: Request, batch: int | None = Query(None, ge=1)):
        return templates.TemplateResponse(request, "import.html", {"batch_id": batch, "limit": LIMIT,
                                          "doi_enabled": settings.doi_enabled, "has_mailto": bool(settings.crossref_mailto)})

    @app.get("/papers/{paper_id}")
    def paper_page(request: Request, paper_id: int, section: int | None = None, offset: int = Query(0, ge=0),
                   classic: bool = False):
        if desktop and not classic:
            query = f"?section={section}" if section is not None else ""
            return RedirectResponse(f"/desktop/papers/{paper_id}{query}", status_code=302)
        paper = library.detail(root, paper_id)
        with connect(root) as db:
            categories = organization.categories(db)
        return templates.TemplateResponse(request, "detail.html", {
            "paper": paper, "body": None if desktop else library.body(root, paper_id, section, limit=50, offset=offset),
            "section_id": section, "offset": offset, "categories": categories, "doi_enabled": settings.doi_enabled,
        })

    @app.get("/papers/{paper_id}/reference-fragment")
    def reference_fragment(request: Request, paper_id: int):
        return templates.TemplateResponse(request, "references.html", {"paper": library.references(root, paper_id),
                                          "doi_enabled": settings.doi_enabled})

    @app.get("/papers/{paper_id}/initial-review")
    def initial_review_fragment(request: Request, paper_id: int):
        results = library.review_detail(root, paper_id)
        return templates.TemplateResponse(request, "review.html", {"paper": results | {"id": paper_id}})

    @app.get("/papers/{paper_id}/body-fragment")
    def body_fragment(request: Request, paper_id: int, section: int | None = None, offset: int = Query(0, ge=0)):
        require_legacy_body()
        return templates.TemplateResponse(request, "body.html", {
            "paper_id": paper_id, "body": library.body(root, paper_id, section, limit=50, offset=offset),
            "section_id": section, "offset": offset,
        })

    @app.get("/papers/{paper_id}/pdf-view/{page_no}")
    def page_view(request: Request, paper_id: int, page_no: int):
        paper, _ = library.pdf_location(root, paper_id, page_no)
        return templates.TemplateResponse(request, "page.html", {"paper": paper, "page_no": page_no})

    @app.get(API + "/health")
    def health():
        execute_once(root, "SELECT id FROM papers LIMIT 1")
        return {"status": "ok", "storage_ready": True, "model_configured": settings.model_configured}

    @app.post(API + "/import-batches", status_code=202)
    async def import_batch(request: Request, idempotency_key: str | None = Header(None, max_length=200)):
        try:
            async with request.form(max_files=LIMIT + 1, max_fields=3) as form:
                files = form.getlist("files")
                if not 1 <= len(files) <= LIMIT or not all(isinstance(file, UploadFile) for file in files):
                    raise RequestError(422, "BATCH_FILE_COUNT", f"每批请选择 1 至 {LIMIT} 份 PDF。")
                batch_id = await run_in_threadpool(accept_upload, root, files, settings.max_pdf_bytes, idempotency_key,
                                                     int(form.get("doi")=="yes") + 2*int(form.get("notes")=="yes"),
                                                     form.get("classify")=="yes")
        except StarletteHTTPException as exc:
            if exc.status_code == 400:
                raise RequestError(422, "BATCH_FILE_COUNT", f"请检查表单，每批最多 {LIMIT} 份 PDF。") from None
            raise
        request.app.state.worker.wake.set()
        return {"batch_id": batch_id, "status_url": f"{API}/import-batches/{batch_id}"}

    @app.get(API + "/import-batches/{batch_id}")
    def progress(batch_id: int):
        return batch_status(root, batch_id, settings.doi_enabled)

    @app.post(API + "/import-files/{file_id}/duplicate-decision", status_code=202)
    def version_decision(file_id: int, body: DuplicateDecision):
        return citations.duplicate_decision(root, file_id, body.decision, settings.doi_enabled,
                                            enqueue_review)

    job_details = {
        body_jobs.BODY: (body_jobs.job_payload, "段落"),
        citations.TYPE: (citations.job_payload, "引文"),
        exports.TYPE: (exports.job_payload, "文件"),
    }

    @app.get(API + "/jobs/{job_id}")
    def job_status(job_id: int, items: str = "all"):
        with connect(root) as db:
            job = fetch_one(db, "SELECT * FROM jobs WHERE id=?", (job_id,))
            if job and job["type"] in job_details:
                payload, unit = job_details[job["type"]]
                if items not in ("all", "failed"):
                    raise RequestError(422, "INVALID_ITEMS_FILTER", f"请选择全部或失败{unit}。")
                return payload(db, job, items)
        reject_if(not job, 404, "JOB_NOT_FOUND", "找不到任务。")
        if job["paper_id"] is not None:
            return job_summary(job) | {"scope": {"paper_id": job["paper_id"]}}
        return {"job_id": job["id"], "type": job["type"], "status": job["status"],
                "scope": {"file_id": job["import_file_id"]}, "retry_of_job_id": job["retry_of_job_id"],
                "error": error_data(job["error_code"])}

    @app.post(API + "/jobs/{job_id}/retry", status_code=202)
    def retry_job(request: Request, job_id: int, body: RetryInput, idempotency_key: str | None = Header(None, max_length=200)):
        reject_if(body.mode not in {"failed", "unfinished"}, 422, "INVALID_RETRY_MODE", "请选择失败或未完成任务。")
        job = execute_once(root, "SELECT paper_id,type FROM jobs WHERE id=?", (job_id,))
        if job and job["type"] in job_details:
            kind = job["type"]
            if kind == exports.TYPE:
                updated = exports.retry(root, job_id, body.mode, idempotency_key, body.file)
                request.app.state.exporter.wake.set()
            elif kind == body_jobs.BODY:
                require_legacy_body()
                updated = body_jobs.retry_body(root, job_id, body.mode, idempotency_key)
                request.app.state.reviewer.notify()
            else:
                reject_if(not settings.doi_enabled, 409, "DOI_DISABLED", "请启用 Crossref 核验后重试。")
                updated = citations.retry(root, job_id, body.mode, idempotency_key)
            with connect(root) as db:
                payload, _ = job_details[kind]
                return payload(db, updated)
        if job and job["paper_id"] is not None:
            updated = retry_review(root, job_id, idempotency_key)
            request.app.state.reviewer.notify()
            return job_summary(updated) | {"status_url": f"{API}/jobs/{updated['id']}"}
        new_id = retry(root, job_id, idempotency_key)
        request.app.state.worker.wake.set()
        return {"job_id": new_id, "retry_of_job_id": job_id, "status": "queued", "status_url": f"{API}/jobs/{new_id}"}

    @app.post(API + "/jobs/{job_id}/control")
    def control_job(request: Request, job_id: int, body: translation_controls.Command):
        result = translation_controls.command(root, job_id, body.action, desktop=desktop)
        request.app.state.reviewer.notify()
        return result

    @app.get(API + "/papers")
    def papers(limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
               category_id: str | None = None, tag_id: list[int] | None = Query(None),
               q: str = Query("", max_length=180), archived: bool = False,
               title: str = Query("", max_length=180), author: str = Query("", max_length=180),
               collection_id: int | None = Query(None, gt=0, le=2**63 - 1),
               anchor_id: int | None = Query(None, gt=0, le=2**63 - 1),
               translation_state: Literal["not_started", "processing", "paused", "cancelled", "needs_resume",
                                          "ready"] | None = None,
               tex_state: Literal["available", "unavailable", "not_started", "preview", "queued", "running", "pausing", "paused",
                                  "attention", "compiled", "published", "needs_rebind"] | None = None,
               research_filter: str = Query("", max_length=8192),
               sort: Literal["newest", "oldest", "title"] = "newest", workspace: bool = False):
        return library.list_papers(root, limit, offset, category_id or None, tag_id or [], q, archived, title, author,
                                   collection_id=collection_id, translation_state=translation_state, sort=sort,
                                   anchor_id=anchor_id, research_filter=research_filter, workspace=workspace, tex_state=tex_state)

    @app.get(API + "/collections")
    def collection_tree():
        return collections.tree(root)

    @app.post(API + "/collections", status_code=201)
    def create_collection(body: collections.CollectionCreate):
        return collections.save(root, body)

    @app.patch(API + "/collections/{collection_id}")
    def edit_collection(body: collections.CollectionEdit, collection_id: int = Path(gt=0, le=2**63 - 1)):
        return collections.save(root, body, collection_id)

    @app.get(API + "/collections/{collection_id}/delete-preview")
    def collection_delete_preview(collection_id: int = Path(gt=0, le=2**63 - 1)):
        return collections.delete_preview(root, collection_id)

    @app.delete(API + "/collections/{collection_id}")
    def delete_collection(collection_id: int = Path(gt=0, le=2**63 - 1),
                          confirmation: str = Query(pattern=r"^[a-f0-9]{64}$")):
        return collections.delete(root, collection_id, confirmation)

    @app.patch(API + "/collections/{collection_id}/memberships")
    def edit_collection_papers(body: collections.MembershipEdit, collection_id: int = Path(gt=0, le=2**63 - 1)):
        return collections.edit_memberships(root, collection_id, body)

    @app.post(API + "/collection-membership-options")
    def collection_membership_options(body: collections.PaperSelection):
        return collections.membership_options(root, body)

    @app.get(API + "/papers/{paper_id}/workspace-detail")
    def workspace_paper_detail(paper_id: int = Path(gt=0, le=2**63 - 1)):
        result = library.workspace_detail(root, paper_id)
        translation = result["translation"]
        translation["error"] = agent_tasks.message(translation.pop("error_code"))
        return result

    @app.get(API + "/agent-tasks")
    def recent_agent_tasks():
        return agent_tasks.recent(root, include_body=not desktop)

    @app.post(API + "/agent-tasks", status_code=202)
    def start_agent_tasks(selection: agent_tasks.AgentSelection):
        if selection.include_body:
            require_legacy_body()
        return agent_tasks.start(root, selection, settings)

    @app.post(API + "/agent-tasks/{task_id}/control")
    def control_agent(request: Request, task_id: int, body: translation_controls.Command):
        result = translation_controls.command(root, task_id, body.action, desktop=desktop, agent=True)
        request.app.state.reviewer.notify()
        return result

    @app.post(API + "/agent-filter")
    async def interpret_agent_filter(body: agent_tasks.FilterInput, request: Request):
        return research.local_filter(root, body.instruction)

    @app.post(API + "/export-options")
    def export_options(selection: exports.Selection):
        require_legacy_body()
        with connect(root, transaction="deferred") as db:
            return {"items": export_content.options(db, selection.paper_ids)}

    @app.post(API + "/exports", status_code=202)
    def submit_export(request: Request, selection: exports.Selection,
                      idempotency_key: str | None = Header(None, max_length=200)):
        if selection.translations:
            require_legacy_body()
        base = "" if desktop else export_content.export_base(settings.local_base_url, str(request.base_url))
        job = exports.start(root, selection, idempotency_key, base)
        request.app.state.exporter.wake.set()
        export_id = job["export_id"]
        return {"export_id": export_id, "job_id": job["id"], "status_url": f"{API}/exports/{export_id}",
                "page_url": f"/exports/{export_id}"}

    @app.get(API + "/exports/{export_id}")
    def export_progress(export_id: int):
        return exports.status(root, export_id)

    @app.get(API + "/exports/{export_id}/download")
    def download_export(export_id: int):
        path = exports.download(root, export_id)
        return FileResponse(path, media_type="application/zip", filename=path.name, headers={"Cache-Control": "no-store"})

    @app.get(API + "/categories")
    def category_options(q: str = "", include_inactive: bool = False):
        with connect(root) as db:
            return {"items": organization.categories(db, include_inactive, q)}

    @app.post(API + "/categories", status_code=201)
    def create_category(body: organization.CategoryCreate):
        return organization.save_category(root, name=body.name)

    @app.patch(API + "/categories/{category_id}")
    def change_category(category_id: int, body: organization.CategoryEdit):
        return organization.save_category(root, body.name, body.active, category_id)

    @app.get(API + "/tags")
    def tag_options(q: str = ""):
        with connect(root) as db:
            return {"items": organization.tags(db, q)}

    @app.get(API + "/papers/{paper_id}")
    def paper_detail(paper_id: int):
        return library.detail(root, paper_id)

    @app.patch(API + "/papers/{paper_id}/archive")
    def archive_paper(paper_id: int, body: ArchiveInput):
        return library.archive_paper(root, paper_id, body.archived)

    @app.get(API + "/papers/{paper_id}/body/{unit_id}/revisions")
    def translation_revisions(paper_id: int, unit_id: int):
        return revisions.history(root, paper_id, unit_id)

    @app.post(API + "/papers/{paper_id}/body/{unit_id}/revisions")
    def save_revision(paper_id: int, unit_id: int, body: RevisionInput):
        reject_if((body.text_zh is None) == (body.restore_id is None), 422, "INVALID_REVISION", "请选择保存校订或恢复一个历史版本。")
        return revisions.save(root, paper_id, unit_id, body.expected, body.text_zh, body.restore_id)

    @app.post(API + "/papers/{paper_id}/review-archive")
    async def review_archive(request: Request, paper_id: int):
        async with request.form(max_files=1, max_fields=0) as form:
            uploaded = form.get("file")
            if not isinstance(uploaded, UploadFile) or (uploaded.size or 0) > 32 * 1024 * 1024:
                raise RequestError(422, "INVALID_AUDIT", "请选择不超过 32 MB 的 I17-5004 验收 ZIP。")
            return await run_in_threadpool(revisions.import_audit, root, paper_id, await uploaded.read())

    @app.post(API + "/reference-audit")
    def audit_submit(body: ref_audit.Selection):
        return ref_audit.submit(settings,body)

    @app.get(API + "/papers/{paper_id}/reference-audit/{version}")
    def audit_history(paper_id: int, version: int):
        with connect(root) as db:
            library.find_paper(db,paper_id)
            snapshot = fetch_one(db, """SELECT changes_json,rows_json FROM ref_versions
                                     WHERE id=? AND paper_id=?""",(version,paper_id))
            reject_if(not snapshot, 404, "VERSION_UNAVAILABLE", "未找到该书目版本。")
            return {"changes":json.loads(snapshot["changes_json"]),
                    "citations":[r["raw_citation"] for r in json.loads(snapshot["rows_json"])]}

    @app.patch(API + "/papers/{paper_id}/reference-audit")
    def audit_decision(paper_id: int, body: ref_audit.Decision):
        return ref_audit.decide(root,paper_id,body)

    @app.get(API + "/papers/{paper_id}/references")
    def paper_references(paper_id: int):
        data = library.references(root, paper_id)
        with connect(root) as db:
            paper = library.read_row(library.find_paper(db, paper_id))
            data["audit"] = ref_audit.report(db,paper_id)
        data["scholar_url"] = bibliography.scholar_url(paper["title"], paper["authors"], paper["year"])
        for ref in data["references"]:
            ref["scholar_url"] = bibliography.reference_search_url(ref)
        return data

    @app.patch(API + "/papers/{paper_id}/organization")
    def update_paper_organization(paper_id: int, body: organization.OrganizationEdit):
        return organization.update_organization(root, paper_id, body)

    from . import note_edits

    @app.put(API + "/papers/{paper_id}/notes")
    def edit_notes(paper_id: int, body: note_edits.Edit):
        return note_edits.save(root, paper_id, body)

    @app.get(API + "/papers/{paper_id}/initial-review")
    def initial_review(paper_id: int):
        return library.review_detail(root, paper_id)

    @app.post(API + "/papers/{paper_id}/initial-review", status_code=202)
    def start_initial_review(request: Request, paper_id: int):
        jobs = begin_review(root, paper_id, settings)
        request.app.state.reviewer.notify()
        return {"paper_id": paper_id, "jobs": jobs}

    @app.get(API + "/papers/{paper_id}/body")
    def paper_body(paper_id: int, scope: str = "full", section_id: int | None = None,
                   limit: int = Query(100, ge=1, le=200), offset: int = Query(0, ge=0)):
        if not ((scope == "full" and section_id is None) or (scope == "section" and section_id is not None)):
            raise RequestError(422, "INVALID_SCOPE", "请选择全文或指定章节。")
        return library.body(root, paper_id, section_id, limit, offset)

    @app.get(API + "/papers/{paper_id}/body-document")
    def body_document(paper_id: int, include_pdf: bool = False):
        return library.body(root, paper_id, limit=-1, include_pdf=include_pdf)

    pdf_reading.routes(app, API, root)

    from . import visual_routes
    visual_routes.mount(app, API, root, catalog, lambda: settings, model_transport)
    tex_routes.mount(app, API, root, catalog, lambda: settings)

    @app.get(API + "/papers/{paper_id}/body-document/markdown")
    def body_markdown(paper_id: int):
        require_legacy_body()
        document = library.body(root, paper_id, limit=-1)
        reject_if(not document["available"], 409, "NO_EXPORTABLE_TRANSLATION", "尚无可导出的正文译文。")
        with connect(root) as db:
            paper = library.find_paper(db, paper_id)
        title = paper["title_zh"] or paper["title"] or paper["original_name"]
        filename = f"paper-{paper_id:06d}-body-zh.md"
        return Response(export_content.full_body_markdown(document, title), media_type="text/markdown",
                        headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"})

    @app.post(API + "/papers/{paper_id}/translation-jobs", status_code=202)
    def start_translation(request: Request, paper_id: int, selection: body_jobs.TranslationScope,
                          idempotency_key: str | None = Header(None, max_length=200)):
        require_legacy_body()
        job = body_jobs.start_body(root, paper_id, selection, idempotency_key)
        with connect(root) as db:
            receipt = body_jobs.job_payload(db, job)
        request.app.state.reviewer.notify()
        return JSONResponse(receipt, status_code=200 if job["status"] == "succeeded" else 202)

    @app.get(API + "/papers/{paper_id}/pdf")
    def original_pdf(paper_id: int):
        paper, path = library.pdf_location(root, paper_id)
        return FileResponse(path, media_type="application/pdf", filename=paper["original_name"],
                            content_disposition_type="inline")

    def page_png(paper_id, page_no, suffix="", clip=()):
        _, source = library.pdf_location(root, paper_id, page_no)
        destination = root / f"pdfs/{paper_id}-page-{page_no}{suffix}.png"
        with images:
            if not destination.is_file():
                temporary = root / f"staging/{uuid4().hex}.png"
                try:
                    run_pdf("render", source, temporary, min(30, settings.pdf_timeout), page_no, *clip)
                    temporary.replace(destination)
                except (OSError, subprocess.SubprocessError):
                    raise RequestError(503, "PDF_RENDER_FAILED", "无法生成页图，请打开原 PDF。", True) from None
                finally:
                    temporary.unlink(missing_ok=True)
        return FileResponse(destination, media_type="image/png")

    @app.get(API + "/papers/{paper_id}/pdf/pages/{page_no}")
    def pdf_page(paper_id: int, page_no: int):
        return page_png(paper_id, page_no)

    @app.get(API + "/papers/{paper_id}/pdf/pages/{page_no}/geometry")
    def pdf_geometry(paper_id: int, page_no: int):
        _, source = library.pdf_location(root, paper_id, page_no)
        temporary = root / f"staging/{uuid4().hex}.json"
        try:
            run_pdf("geometry", source, temporary, min(30, settings.pdf_timeout), page_no)
            return json.loads(temporary.read_text(encoding="utf-8"))
        except (OSError, subprocess.SubprocessError):
            raise RequestError(503, "PDF_RENDER_FAILED", "无法读取 PDF 页面的坐标。", True) from None
        finally:
            temporary.unlink(missing_ok=True)

    @app.get(API + "/papers/{paper_id}/body/{unit_id}/formulas/{index}")
    def formula(paper_id: int, unit_id: int, index: int):
        span = library.formula_location(root, paper_id, unit_id, index)
        return page_png(paper_id, span["page"], f"-unit-{unit_id}-formula-{index}", span["bbox"])

    return app


app = create_app()
