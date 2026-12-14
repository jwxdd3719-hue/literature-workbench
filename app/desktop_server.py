"""Loopback service owned by the desktop window."""

import asyncio
import hmac
import secrets
import re
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal

from .model_connections import ModelBinding
from .model_client import ModelError
from . import research_tariffs
from zipfile import BadZipFile

from starlette.datastructures import Headers
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import agent_tasks, citations, desktop_backup, desktop_tasks, exports, imports, translation_controls
from .config import ROOT
from .db import connect, fetch_one, scalar, execute_once, column, fetch_dicts
from .desktop_profile import DesktopProfile
from .errors import RequestError, invalid_if
from .main import create_app
from .review_tasks import retry_review


def problem(status, message):
    return JSONResponse({"error": {"message": message}}, status_code=status)


SAFE = {"GET", "HEAD", "OPTIONS"}
HEADER = "X-Library-Session"


def stale():
    return problem(409, "文献库已切换或重新加载，操作未执行。请重新确认。")


class LibraryInput(BaseModel):
    path: str = Field(min_length=1, max_length=2000)
    create: bool = False


class ModelInput(BaseModel):
    base_url: str = Field(default="", max_length=500)
    model_name: str = Field(default="", max_length=150)
    key: str = Field(default="", max_length=2560)
    clear: bool = False


class CredentialInput(BaseModel):
    key: str = Field(default="", max_length=2560, repr=False)
    clear: bool = False


class ConnectionInput(CredentialInput):
    name: str = Field(min_length=1, max_length=100)
    base_url: str = Field(min_length=1, max_length=500)
    models: list[Annotated[str, Field(min_length=1, max_length=150)]] = Field(min_length=1, max_length=50)
    make_default: bool = False


class RoleInput(BaseModel):
    role: Literal["primary", "translation", "understanding", "final_review"]
    binding: ModelBinding
    previous: ModelBinding | None


class EffortInput(BaseModel):
    role: Literal["primary", "translation", "understanding", "final_review"]
    binding: ModelBinding
    previous: str = Field(max_length=20)
    effort: str = Field(max_length=20)
    confirmed: bool = False


class ResearchTariffInput(research_tariffs.TariffInput):
    session: str
    binding: ModelBinding


class BackupInput(BaseModel):
    path: str = Field(min_length=1, max_length=2000)
    evidence: str | None = Field(default=None, max_length=2000)


class RestoreInput(BaseModel):
    path: str = Field(min_length=1, max_length=2000)
    parent: str = Field(min_length=1, max_length=2000)
    name: str = Field(min_length=1, max_length=100)


class Runtime:
    def __init__(self, profile):
        self.profile = profile
        self.root = None
        self.app = None
        self.session = None
        self.inflight = 0
        self.idle = asyncio.Event()
        self.idle.set()
        self.change = asyncio.Lock()
        self.notice = ""

    @property
    def key(self):
        return self.app.state.research_session if self.app else ""

    async def open(self, root):
        application = create_app(self.profile.settings(root), desktop=True, model_connections=self.profile.connections)
        session = application.router.lifespan_context(application)
        await session.__aenter__()
        self.root, self.session, self.app = root, session, application

    def jobs_in_progress(self):
        if not self.root:
            return []
        with connect(self.root) as db:
            return column(db, """SELECT id FROM jobs
                       WHERE type NOT IN ('body_translate','organize_paper') AND status IN ('queued','running','waiting_retry') AND control=''
                       AND translation_agent_id IS NULL ORDER BY id""")

    def resume(self, ids):
        if not self.app or not ids:
            return
        with connect(self.root) as db:
            interrupted = {row["id"]: row["type"] for row in db.execute("""SELECT id,type FROM jobs
                           WHERE type NOT IN ('body_translate','organize_paper') AND status='interrupted' AND control='' AND translation_agent_id IS NULL""")}
        model = self.profile.settings(self.root).model_configured
        for job_id in ids:
            kind = interrupted.get(job_id)
            try:
                if kind == "pdf_import":
                    imports.retry(self.root, job_id, None)
                elif kind == exports.TYPE:
                    exports.retry(self.root, job_id, "unfinished", None)
                elif kind == citations.TYPE:
                    citations.retry(self.root, job_id, "unfinished", None)
                elif kind and model:
                    retry_review(self.root, job_id, None)
            except RequestError:
                continue
        self.app.state.worker.wake.set()
        self.app.state.exporter.wake.set()
        self.app.state.reviewer.notify()

    async def stop(self):
        if self.session is not None:
            session = self.session
            visual=self.app.state.visual
            visual.closed=True
            visual.quotes.clear()
            for pid in list(visual.tasks): visual.stop(pid)
            self.app = None
            await self.idle.wait()
            self.session = None
            await session.__aexit__(None, None, None)

    async def __call__(self, scope, receive, send):
        if self.app is None and self.change.locked():
            async with self.change:
                pass
        app = self.app
        if app is None:
            path = scope["path"]
            response = (problem(409, "文献库尚未打开。") if path.startswith("/api/") else
                        RedirectResponse("/desktop", status_code=303))
            await response(scope, receive, send)
            return
        # Validate against the exact application pinned below, after any wait.
        if scope["method"] not in SAFE and Headers(scope=scope).get(HEADER) != self.key:
            await stale()(scope, receive, send)
            return
        scope["library_session"] = self.key
        self.inflight += 1
        self.idle.clear()
        try:
            await app(dict(scope, workbench_desktop=True), receive, send)
        finally:
            self.inflight -= 1
            if not self.inflight:
                self.idle.set()


def local_path(value):
    path = Path(value)
    invalid_if(not path.is_absolute() or path.drive.startswith("\\\\"), "请使用本机磁盘上的绝对路径。")
    return path.resolve()


def select_library(value, create):
    root = local_path(value)
    if create:
        invalid_if(root.exists() and (not root.is_dir() or any(root.iterdir())), "新文献库需要一个空目录。")
    elif not (root / "library.sqlite3").is_file():
        raise ValueError("所选目录里没有 library.sqlite3。")
    return root


def desktop_app(profile_path, token):
    profile = DesktopProfile(profile_path)
    runtime = Runtime(profile)
    cookie = "workbench_" + secrets.token_hex(10)
    templates = Jinja2Templates(directory=ROOT / "app/templates")

    @asynccontextmanager
    async def lifespan(_):
        if previous := profile.data.get("library"):
            try:
                await runtime.open(select_library(previous, False))
                runtime.resume(profile.data.get("resume", []))
                profile.update(resume=[])
            except (OSError, ValueError, RuntimeError, sqlite3.Error):
                runtime.notice = "上次的文献库无法打开。请检查目录是否存在，或是否仍被另一个工作台打开。"
        try:
            yield
        finally:
            if runtime.app:
                progress = runtime.jobs_in_progress()
                await runtime.stop()
                profile.update(resume=progress)

    host = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    host.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1"])
    host.mount("/desktop-assets", StaticFiles(directory=ROOT / "app/static"), name="desktop-assets")

    @host.exception_handler(RequestValidationError)
    async def invalid_input(_, _exc):
        return problem(422, "请检查表单中各项的格式和长度。")

    # Serialize shell commands through validation and dispatch. Mounted library
    # operations run concurrently under Runtime's independent inflight barrier.
    commands = asyncio.Lock()

    @host.middleware("http")
    async def session_guard(request, call_next):
        path = request.url.path
        boot = request.method == "GET" and path == "/desktop/connect"
        presented = request.cookies.get(cookie, "")
        if not boot and (not presented.isascii() or not hmac.compare_digest(presented, token)):
            return problem(403, "请通过桌面应用打开工作台。")
        expected = f"{request.url.scheme}://{request.url.netloc}"
        if request.method not in {"GET", "HEAD", "OPTIONS"} and (
                request.headers.get("origin") != expected or request.headers.get("sec-fetch-site") == "cross-site"):
            return problem(403, "请在桌面应用中提交。")
        if path.startswith("/desktop/api/") and request.method not in SAFE:
            async with commands:
                prior, root = runtime.key, runtime.root
                if request.headers.get(HEADER, "") != prior:
                    return stale()
                response = await call_next(request)
                if runtime.key and (not prior or root == runtime.root):
                    response.headers[HEADER] = runtime.key
        else:
            request.scope["library_session"] = runtime.key
            response = await call_next(request)
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @host.get("/desktop/connect")
    def boot(session: str = ""):
        if not session.isascii() or not hmac.compare_digest(session, token):
            return problem(403, "桌面会话已失效，请重新打开应用。")
        redirect = RedirectResponse("/desktop", status_code=303)
        redirect.set_cookie(cookie, token, httponly=True, samesite="strict")
        return redirect

    import hashlib
    import json

    def session_path(root):
        key = hashlib.sha256(str(root.resolve()).casefold().encode()).hexdigest()
        return profile.path / f"workspace-{key}.json"

    @host.get("/desktop/api/workspace-session")
    def read_session():
        root = runtime.root
        if root:
            try:
                data = json.loads(session_path(root).read_text(encoding="utf8"))
                with connect(root) as db:
                    tabs = [t for t in data["tabs"] if fetch_one(db,
                        "SELECT 1 FROM papers WHERE id=? AND sha256=?", (t["id"], t["sha"]))]
                return {"tabs": tabs, "active": data["active"]}
            except (OSError, ValueError, KeyError, TypeError):
                pass
        return {"tabs": [], "active": "library"}

    @host.put("/desktop/api/workspace-session")
    async def write_session(body: dict):
        root = runtime.root
        if not root or str(root) != body.get("library"):
            return problem(409, "文献库已切换")
        tabs = []
        with connect(root) as db:
            for item in body["tabs"]:
                row = fetch_one(db, "SELECT sha256,coalesce(title,original_name) FROM papers WHERE id=?", (int(item["id"]),))
                if row:
                    tabs.append(dict(id=int(item["id"]), sha=row[0], title=row[1],
                                     mode=item.get("mode") if item.get("mode") in ("translation","compare") else "original",
                                     version=item["version"] if re.fullmatch(r"published|history-[a-f0-9]{32}",
                                                                              str(item.get("version"))) else "draft",
                                     latest=item["latest"] if re.fullmatch(r"[a-f0-9]{32}",
                                                                            str(item.get("latest"))) else None))
        dest = session_path(root)
        temp = dest.with_suffix(".tmp")
        temp.write_text(json.dumps(dict(format=1,tabs=tabs,active=str(body["active"])[:20])), encoding="utf8")
        temp.replace(dest)
        return {"saved": True}

    @host.get("/desktop/exports")
    @host.get("/desktop")
    @host.get("/desktop/settings")
    @host.get("/desktop/research")
    @host.get("/desktop/tasks")
    @host.get("/desktop/papers/{paper_id}")
    def desktop_page(request: Request, paper_id: int | None = None):
        return templates.TemplateResponse(request, "desktop.html", {"paper_id": paper_id})

    @host.get("/desktop/api/tasks")
    async def tasks(removed: bool = False, history: bool = False):
        async with runtime.change:
            if not runtime.app:
                return {"library": None, "groups": {}}
            root = runtime.root
            try:
                groups = await run_in_threadpool(desktop_tasks.list_tasks, profile.settings(root), profile.connections,
                                                 removed=removed, recent=-1 if history else desktop_tasks.HISTORY_LIMIT)
            except (OSError, sqlite3.Error):
                return problem(503, "暂时无法读取后台任务，请稍后重试。")
        return {"library": str(root), "groups": groups,"researchSession":runtime.app.state.research_session}

    @host.post("/desktop/api/tasks/visibility")
    async def task_visibility(body: desktop_tasks.Visibility):
        async with runtime.change:
            root = runtime.root
            if not runtime.app or str(root) != body.library:
                return problem(409, "文献库已切换，请刷新任务列表。")
            try:
                return await run_in_threadpool(desktop_tasks.change_visibility, profile.settings(root),
                                               profile.connections, body)
            except RequestError as exc:
                return problem(409, exc.error["message"])
            except (OSError, sqlite3.Error):
                return problem(503, "任务列表暂时无法更新，请重试。")

    @host.get("/desktop/api/status")
    async def status(view: Literal["full", "library", "activity"] = "full"):
        async with runtime.change:
            return await run_in_threadpool(read_status, runtime.root if runtime.app else None, view)

    def read_status(root, view):
        model = profile.settings(root or profile.path)
        counts = dict(running=0, waiting=0, paused=0, attention=0)
        result = {"library": str(root) if root else None, "task_counts": counts}
        if root:
            with connect(root, transaction="deferred") as db:
                counts.update(desktop_tasks.activity(db, model, profile.connections))
                counts["running"] += scalar(db,
                    "SELECT count(*) FROM visual_jobs WHERE json_extract(state,'$.running')=1")
                if view != "activity":
                    result.update(library_status(db))
        elif view != "activity":
            result.update(active=[], interrupted=[], held=[], tex_tasks=[], agents=[], research_revision=[], auditing=False)
        result["exit_blocked"] = bool(counts["running"] or counts["waiting"])
        if view == "full":
            result.update(role_state(), notice=runtime.notice, release=desktop_backup.release(),
                          model={"base_url": model.model_base_url, "name": model.model_name,
                                 "has_key": bool(model.model_api_key), "configured": bool(root and model.model_configured)},
                          default_folder=str(Path.home() / "Documents" / "Literature Workbench"))
        return result

    def library_status(db):
        active, held = [], []
        research_revision = [tuple(row) for row in db.execute("""
            SELECT status, count(*), max(id), sum(generation)
            FROM research_suggestions WHERE status IN ('pending','insufficient','conflict')
            GROUP BY status ORDER BY status""")]
        jobs = db.execute("""
            SELECT j.id,j.type,j.paper_id,j.status,j.control,j.translation_agent_id,f.batch_id,p.title FROM jobs j
            LEFT JOIN import_files f ON f.id=j.import_file_id LEFT JOIN papers p ON p.id=j.paper_id
            WHERE j.type NOT IN ('body_translate','organize_paper') AND j.translation_agent_id IS NULL AND (j.status IN ('queued','running','waiting_retry')
               OR (j.control='cancelled' AND NOT EXISTS (
                   SELECT 1 FROM jobs newer WHERE newer.paper_id=j.paper_id AND newer.type=j.type AND newer.id>j.id
               )))
            ORDER BY j.status IN ('queued','running','waiting_retry') DESC,j.id DESC LIMIT 100""")
        for row in jobs:
            task = dict(row) | {"status": row["control"] or row["status"],
                                "control": translation_controls.view(row)}
            (held if task["status"] in ("paused", "cancelled") else active).append(task)
        interrupted = fetch_dicts(db, """
            SELECT j.id,j.type,j.paper_id,j.status,f.batch_id,p.title FROM jobs j
            LEFT JOIN import_files f ON f.id=j.import_file_id LEFT JOIN papers p ON p.id=j.paper_id
            WHERE j.type NOT IN ('body_translate','organize_paper') AND j.status='interrupted' AND j.control='' AND j.translation_agent_id IS NULL
            AND NOT EXISTS(SELECT 1 FROM jobs child WHERE child.retry_of_job_id=j.id)
            ORDER BY j.id DESC LIMIT 100""")
        auditing = bool(fetch_one(db, "SELECT 1 FROM ref_runs WHERE state IN ('queued','running') LIMIT 1"))
        tex_tasks = fetch_dicts(db, """
            SELECT t.id,t.paper_id,t.state,t.error_code,p.title FROM tex_tasks t
            JOIN papers p ON p.id=t.paper_id
            WHERE t.state IN ('queued','running','pausing','paused','needs_rebind','attention')
            ORDER BY t.state IN ('queued','running','pausing') DESC,t.id DESC LIMIT 100""")
        return dict(active=active, interrupted=interrupted, held=held, tex_tasks=tex_tasks,
                    research_revision=research_revision, auditing=auditing,
                    agents=agent_tasks.recent_items(db, include_body=False))

    @host.post("/desktop/api/library")
    async def library_open(body: LibraryInput):
        async with runtime.change:
            previous = runtime.root if runtime.app else None
            try:
                root = select_library(body.path, body.create)
                if root != previous:
                    await runtime.stop()
                    await runtime.open(root)
                    profile.update(library=str(root), resume=[])
                runtime.notice = ""
            except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
                if previous and runtime.app is None:
                    await runtime.open(previous)
                return problem(409, str(exc) if type(exc) is ValueError else "无法打开所选文献库，请检查目录权限和占用情况。")
        return {"library": str(root)}

    @host.put("/desktop/api/model")
    async def model(body: ModelInput):
        return await update_model(lambda: profile.model(body.base_url, body.model_name, body.key, body.clear))

    def role_state():
        return {"model_roles": profile.connections.role_choices(),
                "model_efforts": profile.connections.effort_choices(),
                "model_connections": profile.connections.options()}

    @host.get("/desktop/api/model-roles")
    async def get_roles():
        return role_state()

    @host.put("/desktop/api/model-roles")
    async def select_role(body: RoleInput):
        async with runtime.change:
            if profile.connections.role_choices()[body.role] != body.previous:
                return problem(409, "模型选择已更新，请重新选择。")
            if body.role == "primary" and runtime.app:
                busy = execute_once(runtime.root, """SELECT 1 FROM jobs WHERE status IN ('running','queued','waiting_retry')
                        AND control='' AND type NOT IN ('pdf_import','export','doi_verify')
                        UNION ALL SELECT 1 FROM agent_tasks WHERE state IN ('queued','running','pausing')
                        UNION ALL SELECT 1 FROM ref_runs WHERE state IN ('queued','running') LIMIT 1""")
                if busy:
                    return problem(409, "主模型有任务正在处理，请等待完成后再切换。全文翻译不受影响。")
            return update_role(body, profile.connections.select_role, "无法读取凭据或保存模型选择。")

    @host.put("/desktop/api/model-effort")
    async def select_effort(body: EffortInput):
        async with runtime.change:
            return update_role(body, profile.connections.select_effort, "无法读取凭据或保存思考强度。",
                               body.previous, body.effort, body.confirmed)

    def update_role(body, save, failure, *args):
        try:
            save(body.role, body.binding, *args)
            if body.role == "primary" and runtime.app:
                runtime.app.state.use_primary(profile.settings(runtime.root))
        except ValueError as exc:
            return problem(422, str(exc))
        except OSError:
            return problem(503, failure)
        return role_state()

    @host.get("/desktop/api/connections")
    async def get_connections():
        return {"items": profile.connections.options(include_history=True),
                "can_import_legacy": getattr(profile,"can_import_models",lambda: False)()}

    @host.post("/desktop/api/connections/import-legacy")
    async def import_models():
        change = getattr(profile,"import_models",None)
        return await update_model(change) if change else problem(409,"没有可复用的旧版模型配置。")

    @host.put("/desktop/api/research-tariff")
    async def save_research_tariff(body: ResearchTariffInput):
        async with runtime.change:
            if not runtime.app or runtime.app.state.research_session != body.session:
                return problem(409,"文献库已切换，请刷新。")
            gateway = runtime.app.state.research_model
            if profile.connections.role_choices()["primary"] != body.binding:
                return problem(409,"主模型已变化，请刷新费用设置。")
            try:
                tariff = research_tariffs.TariffInput.model_validate(body.model_dump(exclude={"session","binding"}))
                research_tariffs.save(profile,gateway,body.binding,tariff)
            except RequestError as exc:
                return problem(409,exc.error["message"])
            except ValueError as exc:
                return problem(422,str(exc))
            except (OSError,sqlite3.Error,ModelError):
                return problem(409,"无法校验模型凭据或写入共享账本。请检查模型设置与账本文件。")
            return gateway.billing_view()

    @host.post("/desktop/api/connections", status_code=201)
    async def add_connection(body: ConnectionInput):
        return await update_model(lambda: profile.connections.save(None, **body.model_dump()))

    @host.put("/desktop/api/connections/{identifier}")
    async def edit_connection(identifier: str, body: ConnectionInput):
        return await update_model(lambda: profile.connections.save(identifier, **body.model_dump()))

    @host.put("/desktop/api/connections/{identifier}/versions/{version}/credential")
    async def edit_credential(identifier: str, version: int, body: CredentialInput):
        return await update_model(lambda: profile.connections.set_credential(identifier, version, **body.model_dump()))

    @host.delete("/desktop/api/connections/{identifier}")
    async def delete_connection(identifier: str):
        return await update_model(lambda: profile.connections.remove(identifier))

    async def update_model(change):
        async with runtime.change:
            root = runtime.root if runtime.app else None
            try:
                previous = profile.settings(root) if root else None
                identifier = change()
                if root and previous != profile.settings(root):
                    pending = runtime.jobs_in_progress()
                    await runtime.stop()
                    await runtime.open(root)
                    runtime.resume(pending)
            except ValueError as exc:
                return problem(422, str(exc))
            except OSError:
                return problem(503, "写入 Windows 凭据或桌面配置失败。")
        return {"saved": True, "connection_id": identifier, "items": profile.connections.options(include_history=True)}

    @host.post("/desktop/api/backup")
    async def backup(body: BackupInput):
        async with runtime.change:
            if not runtime.app:
                return problem(409, "请先打开要备份的文献库。")
            root = runtime.root
            pending = runtime.jobs_in_progress()
            try:
                destination = local_path(body.path)
                evidence = local_path(body.evidence) if body.evidence else None
                await runtime.stop()
                return await run_in_threadpool(desktop_backup.create, root, destination, evidence)
            except ValueError as exc:
                return problem(422, str(exc))
            except (OSError, BadZipFile, RuntimeError, sqlite3.Error):
                return problem(503, "备份未完成，请检查磁盘空间、文件权限或选中的验收 ZIP。")
            finally:
                if runtime.app is None:
                    await runtime.open(root)
                    runtime.resume(pending)

    @host.post("/desktop/api/restore")
    async def restore(body: RestoreInput):
        async with runtime.change:
            try:
                return await run_in_threadpool(desktop_backup.restore, local_path(body.path), local_path(body.parent), body.name)
            except ValueError as exc:
                return problem(422, str(exc))
            except (OSError, BadZipFile, KeyError, RuntimeError, sqlite3.Error):
                return problem(503, "恢复未完成，请检查 ZIP 完整性、磁盘空间和目录权限。")

    host.mount("/", runtime)
    return host
