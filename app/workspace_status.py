"""Read saved translation progress for desktop lists and details."""

import json
from collections import defaultdict

from . import body_jobs, chinese_pdfs, translation_controls
from .db import dump

ACTIVE_AGENT = ("queued", "running")
UNFINISHED = ("interrupted", "partial", "failed")


def coverage_by_paper(db, ids):
    grouped = defaultdict(list)
    for row in db.execute(
        f"""SELECT u.paper_id,u.id,u.kind,u.page_from,u.original_text='' AS source_gap,
                   has_text(CASE WHEN r.id IS NOT NULL THEN r.text_zh ELSE t.text_zh END) AS saved
            {chinese_pdfs.COVERAGE_FROM}
            WHERE u.paper_id IN (SELECT value FROM json_each(?)) AND {chinese_pdfs.COVERAGE_VISIBLE}""", (ids,)):
        grouped[row["paper_id"]].append(row)
    return grouped


def summaries(db, papers):
    if not papers:
        return {}
    ids = dump([paper["id"] for paper in papers])
    db.create_function("has_text", 1, lambda text: bool((text or "").strip()), deterministic=True)
    coverage = coverage_by_paper(db, ids)
    deliveries = {row["paper_id"]: row for row in db.execute(
        """SELECT paper_id,json_extract(layout_json,'$.preserve') AS preserved
           FROM chinese_pdfs WHERE paper_id IN (SELECT value FROM json_each(?))""", (ids,))}
    agents, full_agents = {}, {}
    for row in db.execute(
        """SELECT * FROM agent_tasks WHERE id IN (
               SELECT max(id) FROM agent_tasks WHERE role='translation'
               AND error_code IS NOT 'CHINESE_PDF_FAILED'
               AND paper_id IN (SELECT value FROM json_each(?)) GROUP BY paper_id,include_body
           ) ORDER BY id""", (ids,)):
        agents[row["paper_id"]] = row
        if row["include_body"]:
            full_agents[row["paper_id"]] = row
    jobs = {(row["paper_id"], row["type"]): row for row in db.execute(
        """SELECT id,paper_id,type,status,scope_json,error_code,control,translation_agent_id FROM jobs WHERE id IN (
               SELECT max(id) FROM jobs WHERE type IN ('body_translate','abstract_translate')
               AND paper_id IN (SELECT value FROM json_each(?)) GROUP BY paper_id,type
           )""", (ids,))}
    body_ids = dump([row["id"] for row in jobs.values() if row["type"] == body_jobs.BODY])
    counts = defaultdict(dict)
    for row in db.execute(
        """SELECT job_id,state,count(*) AS total,sum(reused) AS reused FROM job_items
           WHERE job_id IN (SELECT value FROM json_each(?)) GROUP BY job_id,state""", (body_ids,)):
        counts[row["job_id"]][row["state"]] = (row["total"], row["reused"])
    return {paper["id"]: summarize(paper, coverage[paper["id"]], deliveries.get(paper["id"]),
                                   agents.get(paper["id"]), full_agents.get(paper["id"]),
                                   jobs.get((paper["id"], body_jobs.BODY)),
                                   jobs.get((paper["id"], "abstract_translate")), counts)
            for paper in papers}


def summarize(paper, units, delivery, agent, full_agent, body, abstract, counts):
    preserved = set(json.loads(delivery["preserved"] or "[]")) if delivery else set()
    body_units = [unit for unit in units if unit["kind"] == "body" and unit["id"] not in preserved]
    missing = [unit for unit in body_units if not unit["saved"]]
    fields = chinese_pdfs.missing_metadata(
        paper, any(unit["kind"] == "abstract" and not unit["saved"] and unit["id"] not in preserved for unit in units),
    )
    available = len(body_units) - len(missing)
    active_agent = agent if agent and agent["state"] in ACTIVE_AGENT else None
    active_body = body if body and body["status"] in body_jobs.ACTIVE else None
    active_abstract = abstract if abstract and abstract["status"] in body_jobs.ACTIVE else None
    job = active_body or active_abstract or body
    active = active_agent or active_body or active_abstract
    control = (translation_controls.view(active_agent, agent=True) if active_agent else
               translation_controls.view(active, agent=False) if active else None)
    task_state = control["state"] if control else None
    cancelled = ((full_agent or agent) and (full_agent or agent)["control"] == "cancelled" or
                 body and body["control"] == "cancelled" or abstract and abstract["control"] == "cancelled")
    waiting = ((body and body["status"] in UNFINISHED and not body["control"]) or
               (full_agent and full_agent["state"] == "failed" and not full_agent["control"]) or
               (fields and ((agent and agent["state"] == "failed" and not agent["control"]) or
                            (abstract and abstract["status"] in UNFINISHED and not abstract["control"]))))
    if task_state == "paused":
        state = "paused"
    elif active:
        state = "processing"
    elif body_units and not (missing or fields):
        state = "ready"
    elif cancelled:
        state = "cancelled"
    elif waiting or available:
        state = "needs_resume"
    else:
        state = "not_started"
    progress = None
    if body:
        grouped = counts[body["id"]]
        progress = {name: grouped.get(key, (0, 0))[0] for key, name in body_jobs.PROGRESS_KEYS.items()}
        progress.update(total=sum(total for total, _ in grouped.values()), reused=sum(reused for _, reused in grouped.values()))
    stage = active_agent["stage"] if active_agent else "body" if active_body else "metadata" if active_abstract else None
    task = active_agent or full_agent
    if stage == "pdf":
        stage = "body"
    return {"state": state, "stage": stage, "task_state": task_state, "control": control,
            "error_code": task["error_code"] if state == "needs_resume" and task else None,
            "task_id": task["id"] if task else None, "job_id": job["id"] if job else None,
            "scope": json.loads(body["scope_json"]) if body else None, "progress": progress,
            "body_available": available, "body_total": len(body_units), "metadata_missing": fields,
            "source_gaps": sorted({unit["page_from"] for unit in missing if unit["source_gap"]})}
