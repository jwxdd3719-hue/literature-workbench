"""Persistent execution of local exports from immutable snapshots."""

import hashlib
import json
import logging
from collections import Counter
from datetime import datetime
from typing import Annotated
from uuid import uuid4
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile

from pydantic import Field, model_validator

from .contracts import ClosedModel
from . import body_jobs, export_content as content
from .worker_lifecycle import FileWorker
from .job_requests import job_receipt, request_log, retry_target
from .db import connect, dump, fetch_all, fetch_one, fetch_dicts
from .errors import RequestError, reject_if

LOG = logging.getLogger("workbench")
TYPE = "export"
ACTIVE = {"queued", "running"}
RETRYABLE = {"partial", "failed", "interrupted"}
NOW = "strftime('%Y-%m-%dT%H:%M:%fZ','now')"
MESSAGES = {
    "EXPORT_WRITE_FAILED": "写入导出文件失败，请检查本机磁盘空间和权限。",
    "EXPORT_ARCHIVE_FAILED": "生成 ZIP 失败，请检查本机磁盘空间和权限。",
    "EXPORT_FILE_CHANGED": "导出文件在本机缺失或已变更，可从原快照恢复。",
    "EXPORT_INTERRUPTED": "导出已中断，可恢复未完成的文件。",
    "EXPORT_SNAPSHOT_UNAVAILABLE": "导出快照不可读取，请重新提交导出。",
    "EXPORT_RENDER_FAILED": "生成文件失败，可重试。",
}
PaperID = Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]


class TranslationSelection(body_jobs.TranslationScope):
    paper_id: PaperID


class Selection(ClosedModel):
    paper_ids: list[PaperID] = Field(min_length=1)
    translations: list[TranslationSelection] = Field(default_factory=list)
    include_revision_history: bool = False

    @model_validator(mode="after")
    def normalize_selection(self):
        self.paper_ids = sorted(set(self.paper_ids))
        unique = {(t.paper_id, t.section_id): t for t in self.translations}
        if any(paper_id not in self.paper_ids for paper_id, _ in unique):
            raise ValueError("Translations must belong to selected papers")
        self.translations = sorted(unique.values(), key=lambda t: (t.paper_id, t.section_id or 0))
        return self


def error_data(code):
    return {"code": code, "message": MESSAGES[code], "retryable": code != "EXPORT_SNAPSHOT_UNAVAILABLE"} if code else None


def snapshot_error():
    return RequestError(409, "EXPORT_SNAPSHOT_UNAVAILABLE", MESSAGES["EXPORT_SNAPSHOT_UNAVAILABLE"])


request_job, remember = request_log("export_requests", "fingerprint", "该提交编号已用于另一项导出操作。")


def current_job(db, export_id):
    return fetch_one(db, "SELECT * FROM jobs WHERE export_id=? ORDER BY id DESC LIMIT 1", (export_id,))


def create_job(db, export_id, scope, original=None):
    db.execute("UPDATE exports SET status='queued' WHERE id=?", (export_id,))
    return fetch_one(db, """INSERT INTO jobs(type,export_id,status,scope_json,retry_of_job_id)
                         VALUES(?,?,'queued',?,?) RETURNING *""", (TYPE, export_id, dump(scope), original))


def atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".part")
    try:
        temporary.write_bytes(data)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def start(root, selection, key, base):
    parameters = selection.model_dump()
    if not selection.include_revision_history:
        parameters.pop("include_revision_history")
    serialized = dump(parameters)
    fingerprint = dump(["start", serialized])
    with connect(root, transaction="deferred") as db:
        if previous := request_job(db, key, fingerprint):
            return previous
        saved = content.snapshot(db, selection, base)
    location = f"exports/snapshots/{uuid4().hex}.json"
    keep = False
    try:
        atomic_write(root / location, dump(saved).encode("utf-8"))
        with connect(root, transaction="immediate") as db:
            if previous := request_job(db, key, fingerprint):
                return previous
            export_id = db.execute("INSERT INTO exports(options_json,snapshot_relpath) VALUES(?,?)", (serialized, location)).lastrowid
            name = f"literature-{datetime.now():%Y%m%d-%H%M%S}-{export_id:03d}.zip"
            files = [("index.csv", "index", None, None)]
            files.extend((content.note_path(p), "note", p, None) for p in selection.paper_ids)
            files.extend((path, "translation", scope["paper_id"], scope["section_id"]) for path, scope in saved["translations"].items())
            files.append((name, "archive", None, None))
            db.executemany("INSERT INTO export_files(export_id,path,kind,paper_id,section_id) VALUES(?,?,?,?,?)",
                           [(export_id, *file) for file in files])
            job = remember(db, key, fingerprint, create_job(db, export_id, {}))
        keep = True
        return job
    except OSError:
        raise RequestError(503, "EXPORT_SNAPSHOT_WRITE_FAILED", "无法保存导出快照，请检查磁盘空间和权限。", True) from None
    finally:
        if not keep:
            try:
                (root / location).unlink(missing_ok=True)
            except OSError:
                LOG.warning("event=export_snapshot_cleanup_failed")


def snapshot_available(root, path, error):
    return error != "EXPORT_SNAPSHOT_UNAVAILABLE" and (root / path).is_file()


def retryable_files(db, export_id, mode, file_path=None):
    return db.execute("""
        SELECT id,path FROM export_files f WHERE export_id=?
        AND (state='failed' OR (?='unfinished' AND state IN ('pending','interrupted')))
        AND (? IS NULL OR path=?)
        AND (kind<>'archive' OR state<>'pending' OR NOT EXISTS (
            SELECT 1 FROM export_files WHERE export_id=f.export_id AND kind<>'archive' AND state<>'ready'
        )) ORDER BY id""", (export_id, mode, file_path, file_path))


def task_counts(db, job_id, export_id):
    recorded = dict(db.execute("""
        SELECT item.value->>'state',count(*) FROM jobs j,json_each(j.scope_json,'$.result') item
        WHERE j.id=? GROUP BY 1""", (job_id,)))
    return Counter(recorded or dict(db.execute("""
        SELECT state,count(*) FROM export_files WHERE export_id=? GROUP BY state""", (export_id,))))


def retry(root, job_id, mode, key, file_path=None):
    fingerprint = dump(["retry", job_id, mode, file_path])
    with connect(root, transaction="immediate") as db:
        if previous := request_job(db, key, fingerprint):
            return previous
        job = retry_target(db, job_id, TYPE, "找不到导出任务。")
        export_id = job["export_id"]
        last = current_job(db, export_id)
        scope = {"file": file_path, "mode": mode}
        latest_scope = json.loads(last["scope_json"])
        if (last["status"] in ACTIVE and last["retry_of_job_id"] == job_id
                and all(latest_scope.get(k) == v for k, v in scope.items())):
            return remember(db, key, fingerprint, last)
        reject_if(last["id"] != job_id or last["status"] not in RETRYABLE, 409, "NOTHING_TO_RETRY", "请从最新的失败或中断导出重试。")
        exported = fetch_export(db, export_id)
        if not snapshot_available(root, exported["snapshot_relpath"], last["error_code"]):
            raise snapshot_error()
        selected = retryable_files(db, export_id, mode, file_path).fetchall()
        reject_if(not selected, 409, "NOTHING_TO_RETRY", "没有符合条件的未完成文件。")
        db.executemany("UPDATE export_files SET state='pending',error_code=NULL WHERE id=?", [(f["id"],) for f in selected])
        return remember(db, key, fingerprint, create_job(db, export_id, scope | {"targets": [f["path"] for f in selected]}, job_id))


def fetch_export(db, export_id):
    row = fetch_one(db, "SELECT * FROM exports WHERE id=?", (export_id,))
    reject_if(not row, 404, "EXPORT_NOT_FOUND", "找不到导出记录。")
    return row


def exported_files(db, export_id):
    return fetch_all(db, "SELECT * FROM export_files WHERE export_id=? ORDER BY id", (export_id,))


def file_data(file):
    return {"path": file["path"], "kind": file["kind"], "state": file["state"], "byte_size": file["byte_size"],
            "error": error_data(file["error_code"])}


def job_payload(db, job, items=None):
    scope = json.loads(job["scope_json"])
    files = scope.get("result")
    if files is None:
        files = [file_data(f) for f in exported_files(db, job["export_id"])]
    counts = Counter(f["state"] for f in files)
    target = {"export_id": job["export_id"]}
    if scope.get("file"):
        target["file"] = scope["file"]
    states = ("pending", "running", "ready", "failed", "interrupted")
    progress = {"total": len(files), **{state: counts[state] for state in states}}
    result = job_receipt(job, TYPE, error_data, target, progress, export_id=job["export_id"])
    if items:
        result["items"] = [f for f in files if items != "failed" or f["state"] == "failed"]
    return result


def recent(root):
    with connect(root) as db:
        return fetch_dicts(db, """SELECT id,created_at,status,json_array_length(options_json,'$.paper_ids') AS paper_count
               FROM exports ORDER BY id DESC LIMIT 100""")


def status(root, export_id):
    with connect(root, transaction="deferred") as db:
        exported = fetch_export(db, export_id)
        job = current_job(db, export_id)
        return {"export_id": export_id, "status": exported["status"], "created_at": exported["created_at"],
                "files": [file_data(f) for f in exported_files(db, export_id)], "job_id": job["id"],
                "error": error_data(job["error_code"]),
                "download_url": f"/api/v1/exports/{export_id}/download" if exported["status"] == "succeeded" else None}


def destination(root, export_id, relative):
    return root / "exports" / str(export_id) / relative


def download(root, export_id):
    with connect(root) as db:
        exported = fetch_export(db, export_id)
        archive = fetch_one(db, "SELECT * FROM export_files WHERE export_id=? AND kind='archive'", (export_id,))
    path = destination(root, export_id, archive["path"])
    if exported["status"] == "succeeded" and archive["state"] == "ready":
        if matches(path, archive):
            return path
        with connect(root, transaction="immediate") as db:
            job = current_job(db, export_id)
            if job["status"] == "succeeded":
                set_file(db, archive, "failed", "EXPORT_FILE_CHANGED")
                finish(db, job)
    raise RequestError(409, "EXPORT_NOT_READY", "ZIP 尚未完成或文件已变更。")


def hash_stream(stream):
    return hashlib.file_digest(stream, "sha256").hexdigest()


def digest(path):
    with path.open("rb") as source:
        return hash_stream(source)


def matches(path, file):
    try:
        return path.stat().st_size == file["byte_size"] and digest(path) == file["sha256"]
    except OSError:
        return False


def verify_zip(path, files):
    if not files or any(f["state"] != "ready" or not f["sha256"] for f in files):
        return False
    try:
        with ZipFile(path) as archive:
            if archive.namelist() != [f["path"] for f in files]:
                return False
            for file in files:
                if archive.getinfo(file["path"]).file_size != file["byte_size"]:
                    return False
                with archive.open(file["path"]) as stream:
                    if hash_stream(stream) != file["sha256"]:
                        return False
        return True
    except (OSError, BadZipFile, ValueError, RuntimeError):
        return False


def write_archive(path, files):
    temporary = path.with_name(path.name + ".part")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with ZipFile(temporary, "w", ZIP_DEFLATED) as archive:
            for file in files:
                archive.write(path.parent / file["path"], file["path"])
        if not verify_zip(temporary, files):
            raise OSError("ZIP member integrity check failed")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def set_file(db, file, state, error=None, sha=None, size=None):
    db.execute("UPDATE export_files SET state=?,error_code=?,sha256=?,byte_size=? WHERE id=?", (state, error, sha, size, file["id"]))


def ready_file(db, file, path):
    set_file(db, file, "ready", sha=digest(path), size=path.stat().st_size)


def finish(db, job, interrupted=False, error=None):
    files = exported_files(db, job["export_id"])
    counts = Counter(f["state"] for f in files)
    if counts["ready"] == len(files):
        status = "succeeded"
    elif interrupted:
        status, error = "interrupted", "EXPORT_INTERRUPTED"
    else:
        status = "partial" if counts["ready"] else "failed"
        error = error or next((f["error_code"] for f in files if f["error_code"]), None)
    scope = json.loads(job["scope_json"]) | {"result": [file_data(f) for f in files]}
    db.execute(f"UPDATE jobs SET status=?,error_code=?,scope_json=?,updated_at={NOW} WHERE id=?", (status, error, dump(scope), job["id"]))
    db.execute("UPDATE exports SET status=? WHERE id=?", (status, job["export_id"]))


class ExportWorker(FileWorker):
    def __init__(self, root):
        super().__init__(root, "export", .35, "export_worker_error")

    def recover(self):
        with connect(self.root) as db:
            ids = fetch_all(db, "SELECT id FROM exports WHERE status IN ('running','succeeded')")
        for row in ids:
            export_id = row["id"]
            with connect(self.root) as db:
                job = current_job(db, export_id)
                files = exported_files(db, export_id)
                archive = files[-1]
                path = destination(self.root, export_id, archive["path"])
                if job["status"] == "succeeded" and matches(path, archive):
                    continue
                if verify_zip(path, files[:-1]):
                    ready_file(db, archive, path)
                    finish(db, job)
                    continue
                for f in files[:-1]:
                    if f["state"] == "ready" and not matches(destination(self.root, export_id, f["path"]), f):
                        set_file(db, f, "failed", "EXPORT_FILE_CHANGED")
                    elif f["state"] == "running":
                        set_file(db, f, "interrupted", "EXPORT_INTERRUPTED")
                if archive["state"] == "ready":
                    set_file(db, archive, "failed", "EXPORT_FILE_CHANGED")
                elif archive["state"] == "running":
                    set_file(db, archive, "interrupted", "EXPORT_INTERRUPTED")
                finish(db, job, interrupted=job["status"] == "running")

    def claim(self):
        with connect(self.root, transaction="immediate") as db:
            job = fetch_one(db, "SELECT * FROM jobs WHERE type=? AND status='queued' ORDER BY id LIMIT 1", (TYPE,))
            if job:
                db.execute(f"UPDATE jobs SET status='running',attempt_count=attempt_count+1,updated_at={NOW} WHERE id=?", (job["id"],))
                db.execute("UPDATE exports SET status='running' WHERE id=?", (job["export_id"],))
            return job

    def handle(self, job):
        self.build(job)

    def build(self, job):
        export_id = job["export_id"]
        with connect(self.root) as db:
            exported = fetch_export(db, export_id)
            files = exported_files(db, export_id)
        try:
            snap = json.loads((self.root / exported["snapshot_relpath"]).read_text(encoding="utf-8"))
        except (ValueError, OSError):
            with connect(self.root) as db:
                finish(db, job, error="EXPORT_SNAPSHOT_UNAVAILABLE")
            return
        targets = json.loads(job["scope_json"]).get("targets")
        for file in files[:-1]:
            if self.stop.is_set():
                break
            path = destination(self.root, export_id, file["path"])
            if file["state"] == "ready":
                if matches(path, file):
                    continue
                with connect(self.root) as db:
                    set_file(db, file, "failed", "EXPORT_FILE_CHANGED")
            if targets is None or file["path"] in targets:
                self.perform(job, file, path, lambda: atomic_write(path, content.render(snap, file)))
        with connect(self.root) as db:
            files = exported_files(db, export_id)
        if not self.stop.is_set() and all(f["state"] == "ready" for f in files[:-1]):
            path = destination(self.root, export_id, files[-1]["path"])
            self.perform(job, files[-1], path, lambda: write_archive(path, files[:-1]))
        with connect(self.root) as db:
            finish(db, job, interrupted=self.stop.is_set())

    def perform(self, job, file, path, operation):
        with connect(self.root) as db:
            set_file(db, file, "running")
        try:
            operation()
            with connect(self.root) as db:
                ready_file(db, file, path)
            return
        except OSError:
            code = "EXPORT_ARCHIVE_FAILED" if file["kind"] == "archive" else "EXPORT_WRITE_FAILED"
        except Exception:
            code = "EXPORT_RENDER_FAILED"
        with connect(self.root) as db:
            set_file(db, file, "failed", code)
        LOG.warning("event=export_file_failed export_id=%s job_id=%s file_id=%s code=%s", job["export_id"], job["id"], file["id"], code)
