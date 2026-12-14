"""Local read-only access to a pinned original, compiled draft or publication."""

import json
import re
import subprocess
from datetime import UTC, datetime
from functools import lru_cache
from typing import Literal
from uuid import uuid4

from fastapi import Query
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

from . import library, tex_tasks
from .db import connect, fetch_one, scalar, fetch_dicts
from .errors import RequestError, reject_if
from .imports import run_pdf
from .page_cache import PageCache

Kind = Literal["original", "draft", "published", "history"]


class Position(BaseModel):
    version: str = Field(max_length=64)
    page: int = Field(ge=1)
    zoom: float = Field(ge=0.5, le=4)
    scroll: float = Field(ge=0, le=1000000)
    horizontal: float = Field(ge=0, le=1000000)


def read(root, path, op, *args):
    tmp = root / "staging" / (uuid4().hex + (".png" if op == "render" else ".json"))
    try:
        run_pdf(op, path, tmp, 45, *args)
        return tmp.read_bytes() if op == "render" else json.loads(tmp.read_text(encoding="utf8"))
    except (ValueError, OSError, subprocess.SubprocessError):
        raise RequestError(422, "PDF_UNREADABLE", "无法读取此 PDF，请查看编译日志。") from None
    finally:
        tmp.unlink(missing_ok=True)


@lru_cache(maxsize=96)
def inspect(root, path, size, modified):
    return read(root, path, "inspect")


def candidate(root, task, version):
    if not version or not re.fullmatch("[a-f0-9]{32}", version):
        return None
    folder = root / "tex-artifacts" / str(task["id"])
    path = folder / version / "translation.pdf"
    try:
        if not path.is_file() or not (resolved := path.resolve()).is_relative_to(folder.resolve()) or not resolved.is_relative_to(root.resolve()):
            return None
        stat = path.stat()
        if not (pages := inspect(root, path, stat.st_size, stat.st_mtime_ns)):
            return None
        report = path.with_name("pdf-review.json")
        translation_only = False
        if report.is_file() and report.resolve().is_relative_to(folder.resolve()):
            try:
                translation_only = json.loads(report.read_text(encoding="utf8")).get("translation_only") is True
            except (ValueError, OSError, AttributeError):
                pass
        return dict(translation_only=translation_only, version=version, pages=pages,
                    time=datetime.fromtimestamp(stat.st_mtime, UTC).isoformat())
    except (RequestError, OSError):
        pass


def versions(root, pid):
    with connect(root) as db:
        paper = library.find_paper(db, pid)
        task = tex_tasks.task_row(db, pid, False)
        saved = {r["kind"]: dict(r) for r in db.execute(
            "SELECT * FROM pdf_positions WHERE paper_id=? AND (kind IN ('original','draft','published') OR kind LIKE 'history-%')", (pid,))}
        generation = tex_tasks.generation(db, task["id"]) if task else 0
        missing = scalar(db, "SELECT count(*) FROM tex_items WHERE task_id=? AND status IN ('missing','failed')",(task["id"],)) if task else 0
        waiting = bool(task and tex_tasks.current_operation(db, task["id"]))
        labels = {}
        if task:
            for r in db.execute("SELECT draft,final FROM whole_runs WHERE task=? ORDER BY op",(task["id"],)):
                if r["draft"]: labels.setdefault(r["draft"],"初译版")
                if r["final"]: labels[r["final"]]="终审版"
        history = fetch_dicts(db, "SELECT version,created_at FROM translated_pdfs WHERE task_id=? ORDER BY created_at DESC",
            (task["id"],)) if task else []
        pending = scalar(db, "SELECT count(*) FROM tex_issues WHERE task_id=? AND active=1 AND confirmed=0",
                         (task["id"],)) if task else 0
        job = fetch_one(db, """SELECT json_extract(state,'$.running') running,
            json_extract(state,'$.status') status, json_extract(state,'$.draft.complete') complete,
            json_array_length(state,'$.rows') total,
            (SELECT count(*) FROM json_each(state,'$.rows') WHERE json_extract(value,'$.state')='已完成') done,
            EXISTS(SELECT 1 FROM json_each(state,'$.rows') WHERE json_extract(value,'$.state')='结果未知') uncertain
            FROM visual_jobs WHERE paper=?""", (pid,))
        visual=fetch_dicts(db, f"""SELECT version,created_at,label FROM visual_versions
               WHERE paper=? AND {library.VISUAL_PDF_LABEL} ORDER BY rowid DESC""",(pid,))
    files = {"original": {"version": paper["sha256"], "pages": paper["page_count"]}}
    reason = "尚无译文。"
    if task:
        pub = candidate(root, task, task["published_version"])
        draft = candidate(root, task, task["readable_version"] or task["draft_version"])
        if pub:
            files["published"] = pub
        if draft and (
            not pub
            or draft["version"] != pub["version"]
            and (task["readable_version"] or draft["time"] >= pub["time"])
        ):
            files["draft"] = draft | {"pending": pending}
        reason = "尚无可读译文。"
    labels.update((v["version"], v["label"]) for v in visual)
    if visual:
        if (current := candidate(root,{"id":pid},visual[0]["version"])):
            if "draft" in files: history.insert(0,dict(version=files["draft"]["version"],created_at=files["draft"]["time"]))
            files["draft"]=current | dict(translation_only=True,visual=True)
    history=visual+history
    for kind, f in files.items():
        position = saved.get("history-"+f["version"]) or saved.get(kind)
        if position and f["version"] == position["version"]:
            f["position"] = position
    return {
        "files": files, "visual_job": dict(job) if job else None,
        "generation": generation,"version_labels":labels,
        "waiting": waiting, "missing": missing, "started": bool(task and task["started"]),
        "state": task["state"] if task else "not_started",
        "history": [r for r in history if all(f["version"] != r["version"] for f in files.values())],
        "reason": reason if len(files) == 1 else "",
        "failed": bool(
            task and task["error_code"] in ("TEX_COMPILE_FAILED", "TEX_PROCESS_FAILED", "TEX_PREFLIGHT_FAILED",
                                            "RETRANSLATION_FAILED", "RETRANSLATION_QUALITY_FAILED")
        ),
    }


def version_owner(db, pid, version):
    visual = fetch_one(db, "SELECT 1 FROM visual_versions WHERE paper=? AND version=?", (pid, version))
    return ({"id": pid}, True) if visual else (tex_tasks.task_row(db, pid), False)


def historical(root, pid, version):
    with connect(root) as db:
        library.find_paper(db, pid)
        task, visual = version_owner(db, pid, version)
        if not visual and not fetch_one(db, "SELECT 1 FROM translated_pdfs WHERE task_id=? AND version=?",
                          (task["id"], version)):
            raise RequestError(404, "PDF_UNAVAILABLE", "未找到这份历史译文。")
        pos = fetch_one(db, """SELECT * FROM pdf_positions WHERE paper_id=? AND version=?
                            ORDER BY (kind=?) DESC LIMIT 1""", (pid, version, "history-" + version))
    entry = candidate(root, task, version)
    reject_if(not entry, 404, "PDF_UNAVAILABLE", "历史译文文件缺失或无法读取。")
    if visual: entry.update(visual=True,translation_only=True)
    if pos:
        entry["position"] = dict(pos)
    return entry


def locate(root, pid, kind, version=None):
    entry = historical(root, pid, version) if kind == "history" else versions(root, pid)["files"].get(kind)
    reject_if(not entry or version and entry["version"] != version, 404, "PDF_UNAVAILABLE", "该 PDF 暂不可用或版本已更新，请刷新。")
    if kind == "original": return library.pdf_location(root, pid)[1], entry
    with connect(root) as db:
        task, _ = version_owner(db, pid, entry["version"])
    return root / "tex-artifacts" / str(task["id"]) / entry["version"] / "translation.pdf", entry


def routes(app, api, root):
    pages = PageCache()
    path = api + "/papers/{paper_id}"

    @app.get(path + "/reading")
    def readable(paper_id: int):
        return versions(root, paper_id)

    @app.get(path + "/reading/history/{version}")
    def previous_pdf(paper_id: int, version: str):
        return historical(root, paper_id, version)

    @app.get(path + "/tex/draft-pdf")
    def draft_pdf(paper_id: int):
        file, _ = locate(root, paper_id, "draft")
        return FileResponse(file, media_type="application/pdf", content_disposition_type="inline",
                            filename="draft.pdf", headers={"Cache-Control": "no-store"})

    @app.put(path + "/reading/{kind}")
    def position(paper_id: int, kind: Kind, body: Position):
        with connect(root) as db:
            library.find_paper(db, paper_id)
            if kind == "history" and not fetch_one(db, "SELECT 1 FROM visual_versions WHERE paper=? AND version=?",(paper_id,body.version)) and not fetch_one(db,
                """SELECT 1 FROM translated_pdfs p JOIN tex_tasks t ON t.id=p.task_id
                   WHERE t.paper_id=? AND p.version=?""", (paper_id, body.version)):
                raise RequestError(404, "PDF_UNAVAILABLE", "无法保存该版本的阅读位置。")
            keys = [kind] if kind != "history" else []
            if kind != "original" and re.fullmatch("[a-f0-9]{32}", body.version):
                keys.append("history-" + body.version)
            db.executemany("INSERT OR REPLACE INTO pdf_positions VALUES(?,?,?,?,?,?,?)",
                           ((paper_id, key, body.version, body.page, body.zoom, body.scroll, body.horizontal)
                            for key in keys))
        return {"saved": True}

    @app.get(path + "/reading/{kind}/{version}/{op}")
    def resource(
        paper_id: int,
        kind: Kind,
        version: str,
        op: Literal["image", "text", "search"],
        page: int = Query(1, ge=1),
        q: str = Query("", max_length=160),
    ):
        source, entry = locate(root, paper_id, kind, version)
        reject_if(page > entry["pages"], 404, "PAGE_NOT_FOUND", "页码超出范围。")
        if op == "search": return read(root, source, "search", q) if q.strip() else []
        try:
            stat = source.stat()
        except OSError:
            raise RequestError(404, "PDF_UNAVAILABLE", "PDF 文件不可用，请刷新。") from None
        key = (source, version, stat.st_ino, stat.st_size, stat.st_mtime_ns, op, page)
        if op == "image":
            payload = pages.get(key, lambda: read(root, source, "render", page))
            return Response(payload, media_type="image/png")

        def text_bytes():
            return json.dumps(read(root, source, "text", page), ensure_ascii=False,
                              allow_nan=False, separators=(",", ":")).encode()

        return Response(pages.get(key, text_bytes), media_type="application/json")
