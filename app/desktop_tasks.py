"""Task summaries and reversible per-library list removal."""

import json
from typing import Literal

from pydantic import BaseModel, Field

from . import agent_tasks, citations, crossref, exports, imports, review_tasks, tex_tasks, translation_controls
from .db import connect, fetch_one
from .errors import RequestError

HISTORY_LIMIT = 20
HANDLING = {"waiting_input", "failed", "partial", "interrupted", "attention", "needs_rebind", "compiled"}
RUNNING = {"running", "pausing", "cancelling", "compiling", "reviewing"}
WAITING = {"queued", "waiting_retry"}

JOB_ROWS = """
    WITH eligible AS (
        SELECT j.id,j.created_at,coalesce(nullif(j.control,''),j.status) AS state,
            j.id=CASE j.type WHEN 'pdf_import' THEN (
                SELECT max(id) FROM jobs WHERE import_file_id=j.import_file_id AND type='pdf_import'
            ) WHEN 'export' THEN (
                SELECT max(id) FROM jobs WHERE export_id=j.export_id
            ) ELSE (
                SELECT max(id) FROM jobs WHERE paper_id=j.paper_id AND type=j.type
            ) END AS latest
        FROM jobs j WHERE j.type<>'body_translate' AND j.translation_agent_id IS NULL
    ), visible AS (
        SELECT * FROM eligible WHERE (id IN (SELECT record_id FROM task_trash WHERE source='job'))=:removed
    ), pending AS (
        SELECT id FROM visible WHERE state IN ('queued','running','waiting_retry','pausing','paused','cancelling')
            OR (latest AND state IN ('waiting_input','failed','partial','interrupted'))
    ), recent AS (
        SELECT id FROM visible WHERE state IN ('succeeded','skipped','cancelled')
            OR (NOT latest AND state IN ('failed','partial','interrupted'))
            ORDER BY created_at DESC,id DESC LIMIT :recent
    )
    SELECT j.id,j.type,j.paper_id,j.export_id,j.status,j.control,j.translation_agent_id,j.error_code,
           j.attempt_count,j.retry_of_job_id,j.model_binding,
           e.state,e.latest,e.created_at,p.storage_state,p.version_state,
           CASE WHEN j.type='pdf_import' AND f.state NOT IN ('imported','imported_with_todos') THEN f.original_name
                ELSE coalesce(nullif(p.title_zh,''),nullif(p.title,''),p.original_name,f.original_name) END AS title,
           f.batch_id,f.state AS file_state,f.stage AS file_stage,f.error_code AS file_error,f.staging_relpath,
           x.snapshot_relpath,json_array_length(x.options_json,'$.paper_ids') AS paper_count
    FROM (SELECT id FROM pending UNION ALL SELECT id FROM recent) selected
    JOIN eligible e ON e.id=selected.id JOIN jobs j ON j.id=e.id
    LEFT JOIN import_files f ON f.id=j.import_file_id
    LEFT JOIN papers p ON p.id=coalesce(j.paper_id,f.paper_id)
    LEFT JOIN exports x ON x.id=j.export_id
"""

AGENT_ROWS = """
    WITH eligible AS (
        SELECT a.*,max(id) OVER (PARTITION BY paper_id,role) AS latest,
            coalesce(nullif(control,''),state) AS effective_state
        FROM agent_tasks a WHERE include_body=0 AND error_code IS NOT 'CHINESE_PDF_FAILED'
    ), visible AS (
        SELECT * FROM eligible WHERE (id IN (SELECT record_id FROM task_trash WHERE source='agent'))=:removed
    ), pending AS (
        SELECT id FROM visible WHERE state IN ('queued','running') OR (id=latest AND effective_state='failed')
    ), recent AS (
        SELECT id FROM visible WHERE effective_state IN ('succeeded','cancelled')
            OR (id<>latest AND effective_state='failed')
            ORDER BY created_at DESC,id DESC LIMIT :recent
    )
    SELECT a.*,coalesce(nullif(p.title_zh,''),nullif(p.title,''),p.original_name) AS title,p.storage_state,p.version_state
    FROM (SELECT id FROM pending UNION ALL SELECT id FROM recent) selected
    JOIN eligible a ON a.id=selected.id JOIN papers p ON p.id=a.paper_id
"""

TEX_ROWS = """
    WITH recent AS (
        SELECT id FROM tex_tasks WHERE state='published'
        AND (id IN (SELECT record_id FROM task_trash WHERE source='tex'))=:removed ORDER BY created_at DESC,id DESC LIMIT :recent
    )
    SELECT t.id,t.paper_id,t.state,t.error_code,t.created_at,t.translation_binding,t.review_binding,
           (SELECT coalesce(max(id),0) FROM tex_operations WHERE task_id=t.id) AS generation,
           coalesce(t.readable_version,t.published_version) AS readable,
           coalesce(nullif(p.title_zh,''),nullif(p.title,''),p.original_name) AS title,p.version_state
    FROM tex_tasks t JOIN papers p ON p.id=t.paper_id
    WHERE (t.id IN (SELECT record_id FROM task_trash WHERE source='tex'))=:removed
        AND (t.state IN ('preview','queued','running','pausing','paused','attention','needs_rebind','compiled','compiling','reviewing')
        OR t.id IN (SELECT id FROM recent))
"""


def paper_link(paper_id, suffix=""):
    return f"/desktop/papers/{paper_id}{suffix}"


def available(row):
    return row["storage_state"] == row["version_state"] == "ready"


def doi_progress(counts):
    return {"done": counts["done"] + counts["failed"], "total": counts.total(), "unit": "doi"}


def summary(row, source, kind, state, href, **details):
    return {"id": row["id"], "source": source, "type": kind, "status": state,
            "title": row["title"], "created_at": row["created_at"], "href": href} | details


def job_summary(db, row, settings):
    kind, state, job_id = row["type"], row["state"], row["id"]
    latest, error_code = row["latest"], row["error_code"]
    href = paper_link(row["paper_id"]) if row["paper_id"] else None
    stage = progress = error = None
    actions = []
    retry = False
    if kind == "pdf_import":
        href = f"/import?batch={row['batch_id']}"
        if latest:
            stage = row["file_stage"]
        if state == "waiting_input":
            actions.append("open")
            error = {"message": "库内已有相同已核验 DOI 的论文，文件内容不同。"}
        else:
            error = imports.error_data(error_code)
            retry = (latest and state in {"failed", "interrupted"}
                     and imports.retryable_file(settings.data_dir, row["file_state"], row["file_error"],
                                                row["staging_relpath"]))
    elif kind == "export":
        href = f"/exports/{row['export_id']}"
        counts = exports.task_counts(db, job_id, row["export_id"])
        progress = {"done": counts["ready"], "total": counts.total(), "unit": "files"}
        if state == "running":
            generating = fetch_one(db, "SELECT kind FROM export_files WHERE export_id=? AND state='running' LIMIT 1",
                                    (row["export_id"],))
            if generating:
                stage = "archive" if generating["kind"] == "archive" else "write_files"
        if latest and state in exports.RETRYABLE:
            if exports.snapshot_available(settings.data_dir, row["snapshot_relpath"], error_code):
                retry = exports.retryable_files(db, row["export_id"], "unfinished").fetchone() is not None
            else:
                error_code = "EXPORT_SNAPSHOT_UNAVAILABLE"
            actions.append("open")
        error = exports.error_data(error_code)
    elif kind == "doi_verify":
        href = paper_link(row["paper_id"], "?panel=refs")
        counts = citations.item_counts(db, job_id)
        progress = doi_progress(counts)
        retry = (latest and state in citations.RETRYABLE and settings.doi_enabled and available(row)
                 and any(counts[status] for status in citations.UNFINISHED))
        if state == "waiting_retry" and not error_code:
            item = fetch_one(db, "SELECT error_code FROM doi_job_items WHERE job_id=? AND state='retry_wait' LIMIT 1",
                              (job_id,))
            error_code = item["error_code"] if item else None
        error = crossref.error_data(error_code)
    elif kind in review_tasks.TITLES:
        item = review_tasks.job_summary(row)
        retry = latest and item["can_retry"] and available(row)
        error = item["error"]
        if kind == "reading_notes":
            href = paper_link(row["paper_id"], "?panel=notes")
    if retry:
        actions.append("retry")
    return summary(row, "job", kind, state, href, stage=stage, progress=progress, error=error, actions=actions,
                   control=translation_controls.view(row), paper_count=row["paper_count"], current=latest,
                   binding=json.loads(row["model_binding"]) if row["model_binding"] else None)


def agent_summary(db, row):
    role, state = row["role"], row["effective_state"]
    retry = state == "failed" and row["id"] == row["latest"] and available(row)
    href = paper_link(row["paper_id"], "?panel=refs" if role == "retrieval" else "?panel=notes")
    progress = (doi_progress(citations.item_counts(db, row["doi_job_id"]))
                if row["stage"] == "verify" and row["doi_job_id"] else None)
    message = agent_tasks.message(row["error_code"])
    return summary(row, "agent", role + "_agent", state, href, stage=row["stage"], progress=progress,
                   error={"code": row["error_code"], "message": message} if message else None,
                   actions=["retry"] if retry else [], control=translation_controls.view(row, agent=True),
                   paper_id=row["paper_id"], role=role, current=row["id"] == row["latest"],
                   binding=json.loads(row["model_binding"]) if row["model_binding"] else None)


def tex_summary(db, row, catalog, settings):
    details = tex_tasks.summary(db, row, catalog, settings)
    state = details.pop("state")
    if state in HANDLING:
        details["actions"].append("open")
    details["generation"] = row["generation"]
    details["readable"] = bool(row["readable"])
    href = paper_link(row["paper_id"], "?focus=tex")
    return summary(row, "tex", "tex", state, href, paper_id=row["paper_id"], **details)


AUDIT_ROWS = """SELECT a.*,coalesce(nullif(p.title_zh,''),p.title,p.original_name) title,
          a.id IN (SELECT max(id) FROM ref_runs GROUP BY paper_id) AS current
          FROM ref_runs a JOIN papers p ON a.paper_id=p.id
          WHERE (a.id IN (SELECT record_id FROM task_trash WHERE source='audit'))=:removed
            AND (:recent<0 OR current OR a.state IN ('queued','running'))"""


# Only terminal history is capped. Include every actionable state, irrespective of age.
PENDING = ",".join(f"'{state}'" for state in sorted(RUNNING | WAITING | HANDLING | {"paused"}))
RESEARCH_ROWS = f"""SELECT *, '研究任务 #' || id AS title,
        (SELECT count(*) FROM research_calls WHERE run=research_runs.id) AS calls,
        (SELECT sum(reserve) FROM research_calls WHERE run=research_runs.id) AS reserved,
        (SELECT sum(json_extract(usage,'$[0].total_tokens')) FROM research_calls WHERE run=research_runs.id) AS tokens
        FROM research_runs
        WHERE (removed_at IS NOT NULL)=:removed AND (
            status IN ({PENDING})
            OR id IN (SELECT id FROM research_runs WHERE (removed_at IS NOT NULL)=:removed
                AND status NOT IN ({PENDING})
                ORDER BY created_at DESC,id DESC LIMIT :recent))"""


def task_group(state, current=True):
    if state in RUNNING:
        return "running"
    if state in WAITING:
        return "waiting"
    if state == "paused":
        return "paused"
    if state in HANDLING and current:
        return "attention"
    return "recent"


def activity(db, settings, catalog):
    """Apply the same visibility and actionable-state rules without loading task details."""
    counts = dict(running=0, waiting=0, attention=0, paused=0, recent=0)
    params = dict(removed=0, recent=0)
    for row in db.execute(JOB_ROWS, params):
        counts[task_group(row["state"], row["latest"])] += 1
    for row in db.execute(AGENT_ROWS, params):
        counts[task_group(row["effective_state"], row["id"] == row["latest"])] += 1
    for row in db.execute(TEX_ROWS, params):
        state = row["state"]
        if state not in tex_tasks.BUSY:
            _, _, state, _, _ = tex_tasks.task_controls(db, row, catalog, settings)
        counts[task_group(state)] += 1
    for row in db.execute(AUDIT_ROWS, params):
        state = "needs_rebind" if row["state"] == "configuration" else row["state"]
        counts[task_group(state, row["current"])] += 1
    for state, total in db.execute("""SELECT status,count(*) FROM research_runs
                                     WHERE removed_at IS NULL GROUP BY status"""):
        counts[task_group(state)] += total
    del counts["recent"]
    return counts


def research_summary(row):
    encoded = row["binding"] or ""
    binding = json.loads(encoded) if encoded.startswith("{") else None
    actions = ["open"]
    if row["status"] in {"queued", "running", "paused"}:
        if row["kind"] != "local":
            actions.append("resume" if row["status"] == "paused" else "pause")
        actions.append("revoke")
    return summary(
        row, "research", "research", row["status"], "/desktop/research", stage=row["kind"],
        generation=row["generation"], binding=binding, model=None if binding else encoded,
        calls=row["calls"], reserved=row["reserved"], tokens=row["tokens"],
        progress=dict(done=row["done"], total=row["total"], unit="papers"),
        error={"message": row["error"]} if row["error"] else None, actions=actions,
    )


def list_tasks(settings, catalog, *, removed=False, recent=HISTORY_LIMIT):
    with connect(settings.data_dir, transaction="deferred") as db:
        return collect(db, settings, catalog, removed, recent)


def collect(db, settings, catalog, removed, recent):
    params = {"removed": int(removed), "recent": -1 if removed else recent}
    candidates = [job_summary(db, row, settings) for row in db.execute(JOB_ROWS, params)]
    candidates.extend(agent_summary(db, row) for row in db.execute(AGENT_ROWS, params))
    candidates.extend(tex_summary(db, row, catalog, settings) for row in db.execute(TEX_ROWS, params))
    for r in db.execute(AUDIT_ROWS, params):
        state = r["state"]
        problem = "待配置模型" if state == "configuration" else r["error"]
        if state == "configuration":
            state = "needs_rebind"
        candidates.append(summary(r, "audit", "audit", state, paper_link(r["paper_id"], "?panel=refs"),
            paper_id=r["paper_id"], stage=r["stage"], model=r["model"],
            binding=json.loads(r["model_binding"]) if r["model_binding"] else None,
            progress=dict(done=r["done"], total=r["total"], unit="doi" if r["stage"]=="doi" else "batches"),
            current=bool(r["current"]), error={"message": problem} if problem else None,
            actions=["retry"] if problem and r["current"] else ["open"]))
    for r in db.execute(RESEARCH_ROWS, params):
        candidates.append(research_summary(r))
    groups = {"running": [], "waiting": [], "attention": [], "paused": [], "recent": []}
    for item in sorted(candidates, key=lambda task: (task["created_at"], task["id"], task["source"]), reverse=True):
        state = item["status"]
        current = item.pop("current", True)
        group = task_group(state, current)
        item["removable"] = state in {"succeeded", "skipped", "cancelled", "failed", "partial", "interrupted",
                                       "published", "compiled", "superseded"} or (
            item["source"] == "tex" and state == "attention" and not item["stage"]
            and bool(item["error"] or item["readable"])
        )
        groups[group].append(item)
    if removed:
        return {"deleted": sorted(candidates, key=lambda t: t["created_at"], reverse=True)}
    if recent >= 0:
        groups["recent"] = groups["recent"][:recent]
    return groups


class Record(BaseModel):
    source: Literal["job", "agent", "audit", "tex", "research"]
    id: int = Field(gt=0)
    created_at: str
    status: str
    generation: int = 0


class Visibility(BaseModel):
    library: str
    restore: bool
    records: list[Record] = Field(min_length=1, max_length=1000)


def change_visibility(settings, catalog, body):
    """Validate the complete selection again under the same lock as the write."""
    with connect(settings.data_dir, transaction="immediate") as db:
        groups = collect(db, settings, catalog, body.restore, -1)
        valid = {(t["source"], t["id"]): (t["created_at"], t["status"], t.get("generation", 0))
                 for group in groups.values() for t in group if body.restore or t["removable"]}
        keys = set()
        for record in body.records:
            key = record.source, record.id
            if valid.get(key) != (record.created_at, record.status, record.generation):
                raise RequestError(409, "TASK_CHANGED", "所选任务已变化或尚未结束，请刷新后重试。")
            keys.add(key)
        for source,ident in keys.copy():
            if source=="research":
                db.execute("UPDATE research_runs SET removed_at=CASE WHEN ? THEN NULL ELSE CURRENT_TIMESTAMP END WHERE id=?",
                           (body.restore,ident))
                keys.remove((source,ident))
        if body.restore:
            db.executemany("DELETE FROM task_trash WHERE source=? AND record_id=?", keys)
        else:
            db.executemany("INSERT INTO task_trash(source,record_id) VALUES(?,?)", keys)
    return {"changed": len({(r.source,r.id) for r in body.records})}
