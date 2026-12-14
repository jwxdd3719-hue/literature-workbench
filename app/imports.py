import hashlib
import json
import logging
import os
import subprocess
import sys
import time
from pathlib import PureWindowsPath
from uuid import uuid4

from . import citations, crossref
from .config import ROOT
from .worker_lifecycle import FileWorker
from .job_requests import previous_retry, retry_target
from .db import connect, dump, fetch_all, fetch_one, scalar, execute_once
from .errors import RequestError
from .review_tasks import ACTIVE, RETRYABLE as REVIEW_RETRYABLE, TITLES, enqueue_review, latest_jobs, model_error_data

LOG = logging.getLogger("workbench")
LIMIT = 20
MESSAGES = {
    "PDF_INVALID": "PDF 损坏或格式无效，请重新获取文件。",
    "PDF_ENCRYPTED": "PDF 需要密码，请上传解锁后的副本。",
    "PDF_EMPTY": "文件为空，请检查后重新上传。",
    "PDF_NO_TEXT": "PDF 没有可用文字，请检查原文件。",
    "PDF_TOO_LARGE": "文件超过本机配置的单个 PDF 大小上限。",
    "OCR_REQUIRED": "请先做 OCR，再上传处理后的 PDF。",
    "PDF_PARSE_TIMEOUT": "解析超时，可重试。",
    "PDF_PARSE_FAILED": "解析未能完成，可重试。",
    "STORAGE_WRITE_FAILED": "本机存储写入失败，检查空间与权限后重试。",
    "IMPORT_INTERRUPTED": "上次解析被中断，可恢复。",
    "UPLOAD_MISSING": "暂存文件缺失，请重新上传。",
}
RETRYABLE = {"PDF_PARSE_TIMEOUT", "PDF_PARSE_FAILED", "STORAGE_WRITE_FAILED", "IMPORT_INTERRUPTED"}
COUNTS = ("queued", "processing", "needs_decision", "imported", "imported_with_todos", "duplicate", "failed", "skipped")


def error_data(code):
    return {"code": code, "message": MESSAGES[code], "retryable": code in RETRYABLE} if code else None


def retryable_file(root, state, error, staging_relpath):
    return (state == "failed" and error in RETRYABLE and staging_relpath
            and (root / staging_relpath).is_file())


def stage_file(root, upload, max_bytes):
    name = PureWindowsPath(upload.filename or "paper.pdf").name[:255] or "paper.pdf"
    if upload.size is not None and upload.size > max_bytes:
        return name, None, None, upload.size, "PDF_TOO_LARGE"
    relpath = f"staging/{uuid4().hex}.pdf"
    path = root / relpath
    digest = hashlib.sha256()
    size = 0
    signature = b""
    try:
        with path.open("xb") as stream:
            while chunk := upload.file.read(512 * 1024):
                if not size:
                    signature = chunk[:1024]
                size += len(chunk)
                if size > max_bytes:
                    break
                digest.update(chunk)
                stream.write(chunk)
        code = None
        if size > max_bytes:
            code = "PDF_TOO_LARGE"
        elif not size:
            code = "PDF_EMPTY"
        elif b"%PDF-" not in signature:
            code = "PDF_INVALID"
        if code:
            path.unlink(missing_ok=True)
        return name, None if code else relpath, digest.hexdigest(), size, code
    except OSError:
        path.unlink(missing_ok=True)
        raise


def accept_upload(root, uploads, max_bytes, key, outbound=0, classify=False):
    staged = []
    keep = False
    try:
        for upload in uploads:
            staged.append(stage_file(root, upload, max_bytes))
        fingerprint = hashlib.sha256(dump([(name, digest, size, code)
                                          for name, _, digest, size, code in staged]).encode()).hexdigest()
        with connect(root, transaction="immediate") as db:
            if key:
                existing = fetch_one(db, "SELECT b.*,coalesce(p.outbound,0) outbound,coalesce(p.classify,0) classify FROM import_batches b LEFT JOIN import_policy p ON p.batch=b.id WHERE request_key=?", (key,))
                if existing:
                    if existing["request_digest"] != fingerprint or existing["outbound"] != outbound or existing["classify"] != classify:
                        raise RequestError(409, "IDEMPOTENCY_CONFLICT", "该提交编号已经用于另一组文件。")
                    return existing["id"]
            batch_id = db.execute(
                "INSERT INTO import_batches(request_key, request_digest, file_count) VALUES(?,?,?)",
                (key, fingerprint, len(staged))).lastrowid
            db.execute("""INSERT INTO import_policy(batch,outbound,classify,auto_token)
                          VALUES(?,?,?,(SELECT token FROM research_grants WHERE continuous=1 AND expires>unixepoch()))""",
                       (batch_id,outbound,classify))
            for ordinal, (name, relpath, digest, size, error) in enumerate(staged, 1):
                file_id = db.execute(
                    """INSERT INTO import_files(batch_id, ordinal, original_name, staging_relpath, sha256,
                       byte_size, state, stage, error_code) VALUES(?,?,?,?,?,?,?,?,?)""",
                    (batch_id, ordinal, name, relpath, digest, size, "failed" if error else "queued",
                     "validate", error)).lastrowid
                db.execute("INSERT INTO jobs(import_file_id,status,error_code) VALUES(?,?,?)",
                           (file_id, "failed" if error else "queued", error))
        keep = True
        return batch_id
    except OSError:
        raise RequestError(503, "STORAGE_WRITE_FAILED", MESSAGES["STORAGE_WRITE_FAILED"], True) from None
    finally:
        if not keep:
            for _, relpath, *_ in staged:
                if relpath:
                    (root / relpath).unlink(missing_ok=True)


def batch_status(root, batch_id, doi_enabled=True):
    with connect(root) as db:
        if not fetch_one(db, "SELECT id FROM import_batches WHERE id=?", (batch_id,)):
            raise RequestError(404, "BATCH_NOT_FOUND", "找不到该批次。")
        rows = fetch_all(db,
            """SELECT f.*, (SELECT id FROM jobs WHERE import_file_id=f.id AND type='pdf_import' ORDER BY id DESC LIMIT 1) AS job_id
               FROM import_files f WHERE batch_id=? ORDER BY ordinal""", (batch_id,))
        reviews = {}
        doi_jobs = {}
        for row in rows:
            if row["paper_id"] and row["state"] in {"imported", "imported_with_todos"}:
                paper_id = row["paper_id"]
                pending_evidence = fetch_one(db,
                    """SELECT 1 FROM note_items i JOIN reading_notes n ON i.note_id=n.id
                       WHERE n.paper_id=? AND i.state='needs_review' LIMIT 1""", (paper_id,))
                reviews[paper_id] = (latest_jobs(db, paper_id), bool(pending_evidence))
                doi_jobs[paper_id] = citations.active_doi(db, paper_id)
    files = []
    counts = dict.fromkeys(COUNTS, 0)
    for row in rows:
        actions = []
        state, stage, error = row["state"], row["stage"], error_data(row["error_code"])
        target = row["paper_id"] or row["duplicate_paper_id"]
        if target and state in {"imported", "imported_with_todos", "duplicate", "needs_decision"}:
            actions.append({"type": "open_paper", "href": f"/papers/{target}"})
        if state == "needs_decision":
            actions.append({"type": "duplicate_decision", "file_id": row["id"]})
        if row["error_code"] == "OCR_REQUIRED":
            actions.append({"type": "upload_after_ocr"})
        if retryable_file(root, state, row["error_code"], row["staging_relpath"]):
            actions.append({"type": "retry", "job_id": row["job_id"]})
        post_jobs, pending_evidence = reviews.get(row["paper_id"], ([], False))
        running = next((job for job in post_jobs if job["status"] == "running"), None)
        active = running or next((job for job in post_jobs if job["status"] in ACTIVE), None)
        failed = [job for job in post_jobs if job["type"] != "organize_paper" and job["status"] in REVIEW_RETRYABLE]
        if active:
            state, stage = "processing", active["type"]
            error = model_error_data(active["error_code"])
        elif failed:
            state, stage = "imported_with_todos", failed[0]["type"]
            error = model_error_data(failed[0]["error_code"])
        elif pending_evidence:
            state = "imported_with_todos"
        actions.extend({"type": "retry", "job_id": job["id"], "label": f"重试{TITLES[job['type']]}"}
                       for job in failed)
        if doi_enabled and (doi := doi_jobs.get(row["paper_id"])):
            if doi["status"] in citations.ACTIVE and not active:
                state, stage, error = "processing", citations.TYPE, crossref.error_data(doi["error_code"])
            elif doi["status"] in {"partial", "failed", "interrupted"}:
                if not active:
                    state, stage, error = "imported_with_todos", citations.TYPE, crossref.error_data(doi["error_code"])
                actions.append({"type": "retry", "job_id": doi["id"], "label": "重试 DOI 核验"})
        counts[state] += 1
        files.append({
            "file_id": row["id"], "name": row["original_name"], "state": state, "stage": stage,
            "paper_id": row["paper_id"], "duplicate_paper_id": row["duplicate_paper_id"],
            "actions": actions, "error": error,
        })
    if counts["queued"] == len(files):
        state = "queued"
    elif counts["processing"] or counts["queued"]:
        state = "running"
    elif counts["needs_decision"]:
        state = "waiting_input"
    else:
        state = "finished"
    return {"batch_id": batch_id, "state": state, "total": len(files), "counts": counts, "files": files}


def finish(db, job_id, file_id, state, stage, error=None):
    job_state = {"failed": "failed", "duplicate": "skipped", "needs_decision": "waiting_input"}.get(state, "succeeded")
    db.execute(
        """UPDATE jobs SET status=?, error_code=?, updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
           WHERE id=?""", (job_state, error, job_id))
    db.execute("UPDATE import_files SET state=?, stage=?, error_code=? WHERE id=?", (state, stage, error, file_id))


INSERT_REFERENCE = """INSERT INTO paper_references(source_paper_id,ordinal,original_number,raw_citation,raw_doi,
                      locations_json,parse_state,issue_codes_json) VALUES(?,?,?,?,?,?,?,?)"""


def reference_values(ref):
    return (ref["original_number"], ref["raw_citation"], ref["raw_doi"], dump(ref["locations"]),
            "needs_review" if ref["issues"] else "ready", dump(ref["issues"]))


def persist(db, row, data):
    paper_id = db.execute(
        """INSERT INTO papers(original_name,sha256,byte_size,page_count,title,authors_json,year,
           author_keywords_json,raw_doi,field_states_json,parser_version,parse_state,storage_state)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'staging')""",
        (row["original_name"], row["sha256"], row["byte_size"], data["page_count"], data["title"],
         dump(data["authors"]), data["year"], dump(data["author_keywords"]), data["raw_doi"],
         dump(data["field_states"]), data["parser_version"], data["parse_state"])).lastrowid
    db.execute("UPDATE papers SET pdf_relpath=? WHERE id=?", (f"pdfs/{paper_id}.pdf", paper_id))
    db.execute("UPDATE import_files SET paper_id=?, stage='publish' WHERE id=?", (paper_id, row["id"]))
    db.executemany(
        "INSERT INTO pdf_blocks VALUES(?,?,?,?,?,?,?)",
        [(paper_id, block["page_no"], block["block_no"], block["raw_text"], dump(block["spans"]),
          dump(block["bbox"]), block["role"]) for block in data["blocks"]])
    sections = {}
    for section in data["sections"]:
        sections[section["ordinal"]] = db.execute(
            """INSERT INTO sections(paper_id,parent_id,ordinal,title,page_from,page_to,parse_state,issue_codes_json)
               VALUES(?,?,?,?,?,?,?,?)""",
            (paper_id, sections.get(section["parent"]), section["ordinal"], section["title"],
             section["page_from"], section["page_to"], "needs_review" if section["issues"] else "ready",
             dump(section["issues"]))).lastrowid
    ordinal = 0
    for unit in data["units"]:
        if unit["kind"] == "body":
            ordinal += 1
        db.execute(
            """INSERT INTO source_units(paper_id,section_id,kind,ordinal,original_text,page_from,page_to,
               parse_state,issue_codes_json,locations_json,protected_spans_json) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (paper_id, sections.get(unit.get("section")), unit["kind"], ordinal, unit["original_text"],
             unit["page_from"], unit["page_to"], "needs_review" if unit["issues"] else "ready",
             dump(unit["issues"]), dump(unit["locations"]), dump(unit["protected_spans"])))
    db.executemany(INSERT_REFERENCE, [(paper_id, i, *reference_values(ref))
                                    for i, ref in enumerate(data["references"], 1)])
    return paper_id


def run_pdf(operation, source, output, timeout, *options, stop=None):
    launcher = ["--pdf-worker"] if getattr(sys, "frozen", False) else ["-m", "app.pdf.worker"]
    command = [sys.executable, *launcher, operation, str(source), str(output), *map(str, options)]
    with subprocess.Popen(
        command, cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    ) as process:
        deadline = time.monotonic() + timeout
        while True:
            if stop is not None and stop.is_set():
                process.kill()
                raise InterruptedError
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                process.kill()
                raise subprocess.TimeoutExpired(command, timeout)
            try:
                code = process.wait(timeout=min(remaining, .2) if stop is not None else remaining)
            except subprocess.TimeoutExpired:
                continue
            if code:
                raise subprocess.CalledProcessError(code, command)
            return


class ImportWorker(FileWorker):
    def __init__(self, settings, *, translate_abstract=True):
        super().__init__(settings.data_dir, "pdf-import", .4, "worker_iteration_failed")
        self.timeout = settings.pdf_timeout
        self.doi_enabled = settings.doi_enabled
        self.translate_abstract = translate_abstract

    def recover(self):
        with connect(self.root) as db:
            interrupted = fetch_all(db,
                """SELECT f.*, j.id AS job_id FROM jobs j JOIN import_files f ON f.id=j.import_file_id
                   WHERE j.type='pdf_import' AND j.status='running'""")
        for row in interrupted:
            paper_id = row["paper_id"]
            if paper_id and (self.root / f"pdfs/{paper_id}.pdf").is_file():
                with connect(self.root) as db:
                    self.publish(db, row, paper_id)
                continue
            with connect(self.root) as db:
                if paper_id:
                    db.execute("DELETE FROM papers WHERE id=? AND storage_state='staging'", (paper_id,))
                available = row["staging_relpath"] and (self.root / row["staging_relpath"]).is_file()
                code = "IMPORT_INTERRUPTED" if available else "UPLOAD_MISSING"
                finish(db, row["job_id"], row["id"], "failed", row["stage"], code)
                db.execute("UPDATE jobs SET status='interrupted' WHERE id=?", (row["job_id"],))

    def claim(self):
        with connect(self.root, transaction="immediate") as db:
            row = fetch_one(db,
                """SELECT f.*, j.id AS job_id FROM jobs j JOIN import_files f ON f.id=j.import_file_id
                   WHERE j.type='pdf_import' AND j.status='queued' ORDER BY j.id LIMIT 1""")
            if row:
                db.execute("UPDATE jobs SET status='running' WHERE id=?", (row["job_id"],))
                db.execute("UPDATE import_files SET state='processing', stage='parse_pdf' WHERE id=?", (row["id"],))
            return row

    def publish(self, db, row, paper_id):
        db.execute("UPDATE papers SET storage_state='ready' WHERE id=?", (paper_id,))
        paper = fetch_one(db, "SELECT parse_state FROM papers WHERE id=?", (paper_id,))
        state = "imported_with_todos" if paper["parse_state"] == "needs_review" else "imported"
        db.execute("UPDATE import_files SET staging_relpath=NULL WHERE id=?", (row["id"],))
        finish(db, row["job_id"], row["id"], state, "done")
        policy = scalar(db, """SELECT coalesce(b.outbound,0) FROM import_files f LEFT JOIN import_policy b ON b.batch=f.batch_id
                               WHERE f.id=?""",(row["id"],))
        db.execute("UPDATE research_state SET outbound=? WHERE paper=?", (policy,paper_id))
        ready = citations.prepare_published(db, paper_id, row["id"], self.doi_enabled and policy & 1) == "ready"
        db.execute("""UPDATE research_queue SET auto_token=(
                      SELECT g.token FROM import_files f JOIN import_policy b ON b.batch=f.batch_id
                      JOIN research_grants g ON (g.continuous=1 AND g.token=b.auto_token)
                                             OR (g.continuous=0 AND b.classify=1)
                      WHERE f.id=?) WHERE paper=?""",(row["id"],paper_id))
        if ready and policy & 2:
            enqueue_review(db, paper_id, row["id"], translate_abstract=self.translate_abstract)

    def process(self, row):
        staged = self.root / row["staging_relpath"]
        if not staged.is_file():
            with connect(self.root) as db:
                finish(db, row["job_id"], row["id"], "failed", "validate", "UPLOAD_MISSING")
            return
        with connect(self.root) as db:
            existing = fetch_one(db, "SELECT * FROM papers WHERE sha256=? AND storage_state='ready'", (row["sha256"],))
            if existing:
                if existing["version_state"] == "withdrawn":
                    previous = citations.original_file(db, existing["id"])
                    db.execute("UPDATE papers SET version_state='awaiting_decision' WHERE id=?", (existing["id"],))
                    db.execute("""UPDATE import_files SET paper_id=?,duplicate_paper_id=?,staging_relpath=NULL WHERE id=?""",
                               (existing["id"], previous["duplicate_paper_id"], row["id"]))
                    finish(db, row["job_id"], row["id"], "needs_decision", "doi_verify")
                else:
                    db.execute("UPDATE import_files SET duplicate_paper_id=?, staging_relpath=NULL WHERE id=?",
                               (existing["id"], row["id"]))
                    finish(db, row["job_id"], row["id"], "duplicate", "deduplicate")
        if existing:
            staged.unlink(missing_ok=True)
            return
        temporary = self.root / f"staging/{uuid4().hex}.json"
        try:
            run_pdf("parse", staged, temporary, self.timeout, stop=self.stop)
            output = json.loads(temporary.read_text(encoding="utf-8"))
        finally:
            temporary.unlink(missing_ok=True)
        if code := output.get("error"):
            with connect(self.root) as db:
                stage = "detect_text_layer" if code in {"OCR_REQUIRED", "PDF_NO_TEXT"} else "validate"
                finish(db, row["job_id"], row["id"], "failed", stage, code)
                db.execute("UPDATE import_files SET staging_relpath=NULL WHERE id=?", (row["id"],))
            staged.unlink(missing_ok=True)
            return
        with connect(self.root) as db:
            paper_id = persist(db, row, output["data"])
        staged.replace(self.root / f"pdfs/{paper_id}.pdf")
        with connect(self.root) as db:
            self.publish(db, row, paper_id)
        LOG.info("event=imported paper_id=%s job_id=%s", paper_id, row["job_id"])

    def fail(self, row, code):
        with connect(self.root) as db:
            current = fetch_one(db, "SELECT * FROM import_files WHERE id=?", (row["id"],))
            if current["state"] != "processing":
                return
            paper_id = current["paper_id"]
            if paper_id and (self.root / f"pdfs/{paper_id}.pdf").is_file():
                self.publish(db, row, paper_id)
            else:
                if paper_id:
                    db.execute("DELETE FROM papers WHERE id=? AND storage_state='staging'", (paper_id,))
                finish(db, row["job_id"], row["id"], "failed", current["stage"], code)
        LOG.warning("event=import_failed job_id=%s code=%s", row["job_id"], code)

    def handle(self, row):
        try:
            self.process(row)
        except InterruptedError:
            self.fail(row, "IMPORT_INTERRUPTED")
            execute_once(self.root, "UPDATE jobs SET status='interrupted' WHERE id=? AND status='failed'",
                           (row["job_id"],))
        except subprocess.TimeoutExpired:
            self.fail(row, "PDF_PARSE_TIMEOUT")
        except OSError:
            self.fail(row, "STORAGE_WRITE_FAILED")
        except Exception:
            self.fail(row, "PDF_PARSE_FAILED")


def retry(root, job_id, key):
    with connect(root, transaction="immediate") as db:
        if existing := previous_retry(db, key, job_id):
            return existing["id"]
        job = retry_target(db, job_id, "pdf_import")
        file_id = job["import_file_id"]
        file = fetch_one(db, "SELECT * FROM import_files WHERE id=?", (file_id,))
        active = fetch_one(db,
            "SELECT id FROM jobs WHERE import_file_id=? AND type='pdf_import' AND status IN ('queued','running')", (file_id,))
        if active:
            return active["id"]
        current = scalar(db, """SELECT max(id) FROM jobs WHERE import_file_id=? AND type='pdf_import'""",
                             (file_id,))
        if current != job_id or not retryable_file(root, file["state"], file["error_code"], file["staging_relpath"]):
            raise RequestError(409, "NOTHING_TO_RETRY", "该任务没有可重试的文件。")
        new_id = db.execute(
            "INSERT INTO jobs(import_file_id,status,retry_of_job_id,request_key) VALUES(?,'queued',?,?)",
            (file_id, job_id, key)).lastrowid
        db.execute("UPDATE import_files SET state='queued', error_code=NULL WHERE id=?", (file_id,))
        return new_id
