"""Job lookup and idempotency within the caller’s transaction."""
import json

from .db import fetch_one
from .errors import RequestError


def job_receipt(job, kind, error, scope, progress, **fields):
    return {"job_id": job["id"], "type": kind, "status": job["status"], "scope": scope,
            "progress": progress, "error": error(job["error_code"]), "retry_of_job_id": job["retry_of_job_id"],
            "status_url": f"/api/v1/jobs/{job['id']}", **fields}


def previous_retry(db, key, job_id, *, mode=None):
    if not key:
        return None
    row = fetch_one(db, "SELECT * FROM jobs WHERE request_key=?", (key,))
    if row and (row["retry_of_job_id"] != job_id or
                mode is not None and json.loads(row["scope_json"]).get("mode") != mode):
        message = "该提交编号已用于另一项操作。" if mode is not None else "该提交编号已用于另一个任务。"
        raise RequestError(409, "IDEMPOTENCY_CONFLICT", message)
    return row


def retry_target(db, job_id, kind, message="找不到任务。"):
    if not (job := fetch_one(db, "SELECT * FROM jobs WHERE id=? AND type=?", (job_id, kind))):
        raise RequestError(404, "JOB_NOT_FOUND", message)
    return job


def require_independent(db, job, message):
    if job["control"] or job["translation_agent_id"] is not None:
        raise RequestError(409, "TASK_CONTROL_UNAVAILABLE", message)
    if not fetch_one(db, "SELECT 1 FROM papers WHERE id=? AND version_state='ready'", (job["paper_id"],)):
        raise RequestError(409, "VERSION_UNAVAILABLE", "请先确认论文版本。")


def request_log(table, column, conflict):
    """Bind a fixed schema for job types that keep separate idempotency keys."""
    def lookup(db, key, fingerprint):
        if not key:
            return None
        row = fetch_one(db, f"SELECT {column}, job_id FROM {table} WHERE request_key=?", (key,))
        if row is None:
            return None
        if row[column] != fingerprint:
            raise RequestError(409, "IDEMPOTENCY_CONFLICT", conflict)
        return fetch_one(db, "SELECT * FROM jobs WHERE id=?", (row["job_id"],))

    def remember(db, key, fingerprint, job):
        if key:
            db.execute(f"INSERT INTO {table} (request_key,{column},job_id) VALUES(?,?,?)", (key, fingerprint, job["id"]))
        return job

    return lookup, remember
