"""Persistent controls for a translation pipeline or an independent translation job."""

from typing import Literal

from pydantic import BaseModel

from .db import connect, fetch_all, fetch_one, scalar
from .errors import RequestError, reject_if

ACTIVE_JOBS = ("queued", "running", "waiting_retry")
TRANSLATION_JOBS = ("abstract_translate", "body_translate")
DISPATCHABLE = """j.control='' AND NOT EXISTS (
    SELECT 1 FROM agent_tasks a WHERE a.id=j.translation_agent_id AND a.control<>''
)"""
IN_FLIGHT = """(j.type='body_translate' AND EXISTS (
    SELECT 1 FROM job_items i WHERE i.job_id=j.id AND i.state='running'
)) OR (j.type='abstract_translate' AND j.status='running')"""


class Command(BaseModel):
    action: Literal["pause", "resume", "cancel"]


class StopRequested(Exception):
    """The agent reached a boundary without starting its next step."""


def checkpoint(db, task_id):
    if scalar(db, "SELECT control FROM agent_tasks WHERE id=?", (task_id,)):
        raise StopRequested


def view(row, agent=False):
    if agent and row["role"] != "translation":
        return None
    if not agent and (row["translation_agent_id"] is not None or row["type"] not in TRANSLATION_JOBS):
        return None
    state_column = "state" if agent else "status"
    state = row["control"] or row[state_column]
    actions = {
        "queued": ["pause", "cancel"], "running": ["pause", "cancel"], "waiting_retry": ["pause", "cancel"],
        "pausing": ["cancel"], "paused": ["resume", "cancel"],
    }
    return {"id": row["id"], "kind": "agent" if agent else "job", "state": state,
            "actions": actions.get(state, [])}


def in_flight(db, task_id, agent):
    column = "translation_agent_id" if agent else "id"
    return fetch_one(db, f"SELECT 1 FROM jobs j WHERE j.{column}=? AND ({IN_FLIGHT}) LIMIT 1", (task_id,))


def cancel_job(db, job_id):
    db.execute("""UPDATE job_items SET state='interrupted',error_code=NULL,run_id=NULL,next_attempt_at=0
                  WHERE job_id=? AND state IN ('pending','retry_wait','interrupted')""", (job_id,))
    db.execute("""UPDATE jobs SET control='cancelled',status='interrupted',error_code=NULL
                  WHERE id=?""", (job_id,))


def settle_job(db, job_id):
    control, status = fetch_one(db, "SELECT control,status FROM jobs WHERE id=?", (job_id,))
    if control not in ("pausing", "cancelling") or in_flight(db, job_id, False):
        return
    if control == "cancelling":
        cancel_job(db, job_id)
    else:
        db.execute("UPDATE jobs SET control=? WHERE id=?", ("paused" if status in ACTIVE_JOBS else "", job_id))


def settle_agent(db, task_id, control):
    if in_flight(db, task_id, True): return False
    if control == "cancelling":
        for job in db.execute("""SELECT id FROM jobs WHERE translation_agent_id=?
                                 AND status IN ('queued','running','waiting_retry','interrupted')""", (task_id,)):
            cancel_job(db, job["id"])
        db.execute("""UPDATE agent_tasks SET state='failed',control='cancelled',error_code=NULL
                      WHERE id=?""", (task_id,))
    else:
        db.execute("UPDATE agent_tasks SET state='queued',control='paused' WHERE id=?", (task_id,))
    return True


def require_legacy_body(desktop):
    reject_if(desktop, 410, "LEGACY_BODY_RETIRED", "中文全文请通过「生成 TeX 版」编译导出。")


def command(root, task_id, action, agent=False, *, desktop=False):
    table = "agent_tasks" if agent else "jobs"
    with connect(root, transaction="immediate") as db:
        row = fetch_one(db, f"SELECT * FROM {table} WHERE id=?", (task_id,))
        reject_if(not row, 404, "JOB_NOT_FOUND", "找不到翻译任务。")
        legacy_body = row["include_body"] == 1 if agent else row["type"] == "body_translate"
        if legacy_body:
            require_legacy_body(desktop)
        status = view(row, agent)
        if not status or action not in status["actions"]:
            if status and status["state"] in {
                "pause": ("pausing", "paused"), "cancel": ("cancelling", "cancelled"), "resume": (),
            }[action]:
                return status
            raise RequestError(409, "TASK_CONTROL_UNAVAILABLE", "任务状态已更新，请刷新后操作。")
        active = row["state" if agent else "status"]
        control = {"pause": "pausing", "resume": "", "cancel": "cancelling"}[action]
        db.execute(f"UPDATE {table} SET control=? WHERE id=?", (control, task_id))
        if action != "resume":
            if not agent:
                settle_job(db, task_id)
            elif active != "running":
                settle_agent(db, task_id, control)
        return view(fetch_one(db, f"SELECT * FROM {table} WHERE id=?", (task_id,)), agent)


def retire_body_tasks(db):
    """Settle old desktop body work before the workers start."""
    for row in fetch_all(db, "SELECT id FROM agent_tasks WHERE include_body=1 AND state IN ('queued','running')"):
        settle_agent(db, row["id"], "cancelling")
    for row in fetch_all(db, """SELECT id FROM jobs WHERE type='body_translate' AND control<>'cancelled'
                             AND status IN ('queued','running','waiting_retry','interrupted')"""):
        cancel_job(db, row["id"])


def recover(db):
    """Recover interrupted claimed operations before workers can claim more work."""
    resumable = """SELECT id FROM jobs WHERE control IN ('pausing','paused','cancelling')
                   OR (translation_agent_id IS NOT NULL AND status IN ('running','waiting_retry','interrupted')
                       AND control='' AND translation_agent_id IN (
                           SELECT id FROM agent_tasks WHERE state IN ('queued','running')
                       ))"""
    db.execute(f"""UPDATE job_items SET state='pending',run_id=NULL,next_attempt_at=0
                   WHERE state IN ('running','interrupted') AND job_id IN ({resumable})""")
    db.execute(f"""UPDATE jobs SET status='queued',error_code=NULL,next_attempt_at=0
                   WHERE status IN ('running','waiting_retry','interrupted') AND id IN ({resumable})""")
    for job in db.execute("SELECT id FROM jobs WHERE control IN ('pausing','cancelling')"):
        settle_job(db, job["id"])
    for task in db.execute("SELECT id,control FROM agent_tasks WHERE control IN ('pausing','cancelling')"):
        settle_agent(db, task["id"], task["control"])
