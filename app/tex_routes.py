"""TeX HTTP boundary with the current per-library settings."""
from typing import Literal

from fastapi import Request
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool

from . import tex_tasks
from .db import connect, fetch_one
from .errors import RequestError, reject_if


def validate_confirmation(request, body):
    if request.scope.get("workbench_desktop") and not body.quote and body.action in tex_tasks.PAID_ACTIONS:
        raise RequestError(409, "TASK_CHANGED", "请刷新范围并确认费用后再提交。")


def mount(app, api, root, catalog, get_settings):
    @app.post(api + "/papers/{paper_id}/translation", status_code=202)
    async def submit_translation(request: Request, paper_id: int, body: tex_tasks.TranslationRequest):
        validate_confirmation(request, body)
        await run_in_threadpool(tex_tasks.submit_translation, root, paper_id, body, catalog, get_settings(), request.scope.get("library_session"))
        request.app.state.tex.wake.set()
        return {"paper_id": paper_id, "accepted": True}

    @app.get(api + "/papers/{paper_id}/tex")
    def tex_status(paper_id: int):
        return tex_tasks.status(root, paper_id, catalog, get_settings())

    @app.post(api + "/papers/{paper_id}/tex")
    def tex_preview(paper_id: int):
        tex_tasks.preview(root, paper_id, timeout=get_settings().pdf_timeout)
        return tex_tasks.status(root, paper_id, catalog, get_settings())

    @app.post(api + "/papers/{paper_id}/tex/quote")
    def tex_quote(request: Request, paper_id: int, body: tex_tasks.Command | tex_tasks.TranslationRequest):
        return tex_tasks.quote(root, paper_id, body, catalog, request.scope.get("library_session"))

    @app.patch(api + "/papers/{paper_id}/tex")
    async def control_tex(request: Request, paper_id: int, body: tex_tasks.Command):
        validate_confirmation(request, body)
        run = await run_in_threadpool(tex_tasks.command, root, paper_id, body, catalog, get_settings(), request.scope.get("library_session"))
        pending = getattr(request.app.state.tex,"whole_wait",None)
        if body.action=="pause" and pending and pending[0]==paper_id:
            pending[1].cancel()
        request.app.state.tex.wake.set()
        if run:
            from .translation_trace import project
            try:
                await run_in_threadpool(project,get_settings(),run)
            except OSError:
                raise RequestError(503,"TEX_TRACE_FAILED","修改已保存，日志导出失败。请刷新并检查磁盘。") from None
        return await run_in_threadpool(tex_tasks.status, root, paper_id, catalog, get_settings())

    @app.get(api + "/papers/{paper_id}/tex/history/{item_id}")
    def tex_history(paper_id: int, item_id: str):
        return tex_tasks.history(root, paper_id, item_id)

    @app.get(api + "/papers/{paper_id}/tex/trace/{run}")
    def diagnostics(paper_id: int, run: str, export: bool = False):
        from fastapi.responses import Response
        from . import translation_trace as trace
        with connect(root) as db:
            tid = tex_tasks.task_row(db, paper_id)["id"]
            records = trace.rows(db, run)
            reject_if(not records or any(e["task"] != tid for e in records), 404, "TRACE_MISSING", "找不到本次日志。")
        report = trace.summary(records)
        if export:
            return Response(report, media_type="text/markdown",
                            headers={"Content-Disposition": f'attachment; filename="translation-{run}.md"'})
        return {"summary":report, "events":records}

    @app.post(api + "/papers/{paper_id}/tex/trace/{run}/private")
    def evidence(paper_id: int, run: str, delete: bool = False):
        from fastapi.responses import JSONResponse
        from . import translation_private
        with connect(root) as db:
            tid = tex_tasks.task_row(db,paper_id)["id"]
            if not fetch_one(db, "SELECT 1 FROM translation_events WHERE task=? AND run=?", (tid,run)):
                raise RequestError(404,"TRACE_MISSING","找不到本次日志。")
        return JSONResponse(translation_private.read(get_settings(),run,delete),headers={"Cache-Control":"no-store"})

    @app.get(api + "/papers/{paper_id}/tex/final")
    def final_results(paper_id:int,op:int|None=None,offset:int=0,limit:int=500):
        from .tex_final_review import details
        return details(root,paper_id,op,offset,limit)

    @app.get(api + "/papers/{paper_id}/tex/{artifact}")
    def tex_download(paper_id: int, artifact: Literal["draft", "source", "pdf", "log"], download: bool = False):
        with connect(root) as db:
            path = tex_tasks.artifact_path(root, tex_tasks.task_row(db, paper_id), artifact)
        reject_if(path is None, 404, "TEX_ARTIFACT_UNAVAILABLE", "该文件尚未生成。")
        media = {"pdf": "application/pdf", "source": "application/zip", "draft": "application/zip", "log": "text/plain"}
        name = {"pdf": "zh.pdf", "source": "source.zip", "draft": "draft.zip", "log": "compile.log"}
        return FileResponse(path, media_type=media[artifact], filename=f"paper-{paper_id:06d}-{name[artifact]}",
                            content_disposition_type="inline" if artifact == "pdf" and not download else "attachment",
                            headers={"Cache-Control": "no-store"})
