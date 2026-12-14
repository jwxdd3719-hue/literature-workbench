"""Persistent DOI work, directed library connections, and same-DOI version decisions."""

import asyncio
import json
import logging
import time
from collections import Counter

from .worker_lifecycle import poll_jobs, stop_dispatcher
from . import citation_text, crossref, datacite
from .job_requests import job_receipt, previous_retry, retry_target
from .db import connect, dump, fetch_all, fetch_one, scalar, column
from .errors import RequestError, reject_if

LOG = logging.getLogger("workbench")
TYPE = "doi_verify"
ACTIVE = ("queued", "running", "waiting_retry")
RETRYABLE = {"partial", "failed", "interrupted"}
UNFINISHED = ("failed", "pending", "interrupted", "retry_wait")
VISIBLE = "storage_state='ready' AND version_state='ready'"
NOW = "strftime('%Y-%m-%dT%H:%M:%fZ','now')"


def paper_input(row):
    return dict(row) | {"authors": json.loads(row["authors_json"])}


def resolve(db, ref):
    source = ref["source_paper_id"]
    doi = ref["verified_doi"]
    if doi:
        matches = fetch_all(db, f"SELECT id FROM papers WHERE {VISIBLE} AND id<>? AND verified_doi=?", (source, doi))
        if matches:
            return decision_for(matches, "verified_doi")
    if not all(ref[field] for field in ("title_key", "first_author_key", "year")):
        return None, "unmatched", None
    matches = fetch_all(db,
        f"""SELECT id FROM papers WHERE {VISIBLE} AND id<>? AND title_key=? AND first_author_key=? AND year=?
            AND (? IS NULL OR verified_doi IS NULL OR verified_doi=?)""",
        (source, ref["title_key"], ref["first_author_key"], ref["year"], doi, doi))
    return decision_for(matches, "bibliographic") if matches else (None, "unmatched", None)


def decision_for(matches, basis):
    return (matches[0]["id"], "matched", basis) if len(matches) == 1 else (None, "ambiguous", basis)


def update_link(db, ref):
    target, state, basis = resolve(db, ref)
    db.execute("UPDATE paper_references SET target_paper_id=?,match_state=?,match_basis=? WHERE id=?",
               (target, state, basis, ref["id"]))


def recheck_target(db, paper_id):
    p = fetch_one(db, "SELECT * FROM papers WHERE id=?", (paper_id,))
    refs = fetch_all(db,
        """SELECT * FROM paper_references WHERE target_paper_id=? OR verified_doi=?
           OR (title_key=? AND first_author_key=? AND year=?)""",
        (p["id"], p["verified_doi"], p["title_key"], p["first_author_key"], p["year"]))
    for ref in refs:
        update_link(db, ref)


def prepare(db, paper):
    citation_text.index_paper(db, paper)
    refs = fetch_all(db, "SELECT * FROM paper_references WHERE source_paper_id=?", (paper["id"],))
    for ref in refs:
        citation_text.index_reference(db, ref)
    db.execute("UPDATE papers SET citations_prepared=1,doi_state=CASE WHEN raw_doi IS NOT NULL THEN 'pending' END WHERE id=?",
               (paper["id"],))


def original_file(db, paper_id):
    return fetch_one(db, "SELECT * FROM import_files WHERE paper_id=? ORDER BY id DESC LIMIT 1", (paper_id,))


def mark_version_job(db, file_id, state):
    db.execute(f"""UPDATE jobs SET status=?,updated_at={NOW} WHERE id=(
                    SELECT max(id) FROM jobs WHERE import_file_id=? AND type='pdf_import')""", (state, file_id))


def enqueue(db, paper_id, file_id):
    if fetch_one(db, "SELECT id FROM jobs WHERE paper_id=? AND type=?", (paper_id, TYPE)):
        return
    refs = column(db, "SELECT id FROM paper_references WHERE source_paper_id=? AND doi_state='pending' ORDER BY ordinal",
                                     (paper_id,))
    own = scalar(db, "SELECT doi_state FROM papers WHERE id=?", (paper_id,))
    units = ([None] if own == "pending" else []) + refs
    if units:
        create_job(db, file_id, paper_id, units)


def create_job(db, file_id, paper_id, units, original=None, key=None):
    job = fetch_one(db,
        """INSERT INTO jobs(import_file_id,paper_id,type,status,retry_of_job_id,request_key)
           VALUES(?,?,?,'queued',?,?) RETURNING *""", (file_id, paper_id, TYPE, original, key))
    db.executemany("INSERT INTO doi_job_items(job_id,reference_id) VALUES(?,?)", [(job["id"], ref) for ref in units])
    return job


def save_result(db, paper_id, reference_id, outcome, error=None):
    fields = (outcome.state, outcome.doi, outcome.source, error)
    if reference_id is None:
        db.execute(f"""UPDATE papers SET doi_state=?,verified_doi=?,doi_source=?,doi_error_code=?,
                      doi_checked_at={NOW},doi_metadata_json=? WHERE id=?""",
                   (*fields, dump(outcome.metadata or {}), paper_id))
    else:
        ref = fetch_one(db,
            f"""UPDATE paper_references SET doi_state=?,verified_doi=?,doi_source=?,doi_error_code=?,
                doi_checked_at={NOW} WHERE id=? RETURNING *""", (*fields, reference_id))
        update_link(db, ref)


def check_versions(db, doi):
    versions = fetch_all(db, f"SELECT id FROM papers WHERE {VISIBLE} AND verified_doi=? ORDER BY id", (doi,))
    if len(versions) > 1:
        primary = versions[0]["id"]
        for p in versions[1:]:
            file = original_file(db, p["id"])
            if file and file["decision"] != "keep_separate":
                db.execute("UPDATE papers SET version_state='awaiting_decision' WHERE id=?", (p["id"],))
                db.execute("UPDATE import_files SET state='needs_decision',stage='doi_verify',duplicate_paper_id=? WHERE id=?",
                           (primary, file["id"]))
                mark_version_job(db, file["id"], "waiting_input")
                recheck_target(db, p["id"])


def prepare_published(db, paper_id, file_id, doi_enabled):
    paper = fetch_one(db, "SELECT * FROM papers WHERE id=?", (paper_id,))
    prepare(db, paper)
    paper = fetch_one(db, "SELECT * FROM papers WHERE id=?", (paper_id,))
    if paper["doi_key"]:
        peers = fetch_all(db, f"SELECT doi_metadata_json FROM papers WHERE {VISIBLE} AND verified_doi=? AND id<>?",
                           (paper["doi_key"], paper_id))
        for peer in peers:
            metadata = json.loads(peer["doi_metadata_json"])
            if metadata and crossref.exact(dict(paper), metadata):
                save_result(db, paper_id, None, crossref.Result("verified", paper["doi_key"], "crossref_direct", metadata))
                check_versions(db, paper["doi_key"])
                break
    for ref in fetch_all(db, "SELECT * FROM paper_references WHERE source_paper_id=?", (paper_id,)):
        update_link(db, ref)
    recheck_target(db, paper_id)
    if doi_enabled:
        enqueue(db, paper_id, file_id)
    return scalar(db, "SELECT version_state FROM papers WHERE id=?", (paper_id,))


def duplicate_decision(root, file_id, decision, doi_enabled, enqueue_review):
    with connect(root, transaction="immediate") as db:
        file = fetch_one(db, "SELECT * FROM import_files WHERE id=?", (file_id,))
        reject_if(not file, 404, "IMPORT_FILE_NOT_FOUND", "找不到该导入文件。")
        if file["decision"] == decision:
            return {"file_id": file_id, "state": file["state"]}
        if file["state"] != "needs_decision" or file["decision"] is not None:
            raise RequestError(409, "NO_PENDING_DECISION", "该文件没有等待处理的版本确认。")
        paper_id = file["paper_id"]
        if decision == "keep_separate":
            paper = fetch_one(db, "UPDATE papers SET version_state='ready' WHERE id=? RETURNING parse_state", (paper_id,))
            state = "imported_with_todos" if paper["parse_state"] == "needs_review" else "imported"
            policy = scalar(db, "SELECT outbound FROM research_state WHERE paper=?", (paper_id,))
            if policy & 2:
                enqueue_review(db, paper_id, file_id)
            if doi_enabled and policy & 1:
                enqueue(db, paper_id, file_id)
        else:
            db.execute("UPDATE papers SET version_state='withdrawn' WHERE id=?", (paper_id,))
            state = "skipped"
        db.execute("UPDATE import_files SET state=?,stage='done',decision=? WHERE id=?", (state, decision, file_id))
        mark_version_job(db, file_id, "skipped" if state == "skipped" else "succeeded")
        recheck_target(db, paper_id)
        return {"file_id": file_id, "state": state}


def active_doi(db, paper_id):
    return fetch_one(db, "SELECT * FROM jobs WHERE paper_id=? AND type=? ORDER BY id DESC LIMIT 1", (paper_id, TYPE))


def retry(root, job_id, mode, key):
    with connect(root, transaction="immediate") as db:
        if existing := previous_retry(db, key, job_id, mode=mode):
            return existing
        previous = retry_target(db, job_id, TYPE)
        paper_id = previous["paper_id"]
        paper = fetch_one(db, f"SELECT * FROM papers WHERE {VISIBLE} AND id=?", (paper_id,))
        reject_if(not paper, 409, "VERSION_UNAVAILABLE", "请先确认论文版本。")
        if not fetch_one(db, "SELECT 1 FROM research_state WHERE paper=? AND outbound & 1",(paper_id,)):
            raise RequestError(409, "DOI_DISABLED", "请先明确启动本篇检索。")
        latest = active_doi(db, paper_id)
        if latest["id"] != job_id and latest["retry_of_job_id"] == job_id and latest["status"] in ACTIVE:
            if json.loads(latest["scope_json"]).get("mode") == mode:
                return latest
        if latest["id"] != job_id or latest["status"] not in RETRYABLE:
            raise RequestError(409, "NOTHING_TO_RETRY", "当前 DOI 任务没有可恢复的引文。")
        states = ("failed",) if mode == "failed" else UNFINISHED
        placeholders = ",".join("?" for _ in states)
        units = [row["reference_id"] for row in db.execute(
            f"SELECT reference_id FROM doi_job_items WHERE job_id=? AND state IN ({placeholders}) ORDER BY id", (job_id, *states))]
        reject_if(not units, 409, "NOTHING_TO_RETRY", "当前 DOI 任务没有可恢复的引文。")
        for unit in units:
            if unit is None:
                db.execute("UPDATE papers SET doi_state='pending',doi_error_code=NULL WHERE id=?", (paper_id,))
            else:
                db.execute("UPDATE paper_references SET doi_state='pending',doi_error_code=NULL WHERE id=?", (unit,))
        job = create_job(db, previous["import_file_id"], paper_id, units, job_id, key)
        return fetch_one(db, "UPDATE jobs SET scope_json=? WHERE id=? RETURNING *", (dump({"mode": mode}), job["id"]))


def item_counts(db, job_id):
    return Counter(dict(db.execute("SELECT state,count(*) FROM doi_job_items WHERE job_id=? GROUP BY state", (job_id,))))


def job_payload(db, job, item_filter=None):
    counts = item_counts(db, job["id"])
    states = ("done", "failed", "pending", "running", "retry_wait", "interrupted")
    progress = {"total": counts.total(), **{state: counts[state] for state in states}}
    result = job_receipt(job, TYPE, crossref.error_data, {"paper_id": job["paper_id"]}, progress)
    if item_filter:
        rows = db.execute("SELECT * FROM doi_job_items WHERE job_id=? ORDER BY id", (job["id"],))
        result["items"] = [{"reference_id": row["reference_id"], "state": row["state"], "attempt_count": row["attempt_count"],
                            "error": crossref.error_data(row["error_code"])} for row in rows
                           if item_filter != "failed" or row["state"] == "failed"]
    return result


def recover(db, job_id=None):
    jobs = fetch_all(db, "SELECT id FROM jobs WHERE type=? AND status IN ('running','waiting_retry') AND (? IS NULL OR id=?)",
                      (TYPE, job_id, job_id))
    for job in jobs:
        db.execute("""UPDATE doi_job_items SET state='interrupted',error_code='DOI_INTERRUPTED'
                      WHERE job_id=? AND state IN ('running','retry_wait')""", (job["id"],))
        db.execute(f"UPDATE jobs SET status='interrupted',error_code='DOI_INTERRUPTED',updated_at={NOW} WHERE id=?", (job["id"],))


class CitationWorker:
    def __init__(self, settings, transport=None):
        self.settings = settings
        self.root = settings.data_dir
        self.client = crossref.Crossref(settings, transport)
        self.preprints = datacite.DataCite(settings, transport)
        self.task = None

    def start(self):
        with connect(self.root, transaction="immediate") as db:
            recover(db)
            legacy = fetch_all(db, "SELECT * FROM papers WHERE storage_state='ready' AND citations_prepared=0")
            for paper in legacy:
                prepare(db, paper)
            if legacy:
                for ref in db.execute("SELECT * FROM paper_references"):
                    update_link(db, ref)
            if self.settings.doi_enabled:
                for paper in fetch_all(db, f"SELECT id FROM papers WHERE {VISIBLE} AND id IN (SELECT paper FROM research_state WHERE outbound & 1)"):
                    if (file := original_file(db, paper["id"])):
                        enqueue(db, paper["id"], file["id"])
        if self.settings.doi_enabled:
            self.task = asyncio.create_task(self.loop())

    async def close(self):
        await stop_dispatcher(self.task)
        await self.client.client.aclose()
        await self.preprints.client.aclose()

    def claim(self):
        with connect(self.root, transaction="immediate") as db:
            item = fetch_one(db,
                """SELECT i.*,j.paper_id FROM doi_job_items i JOIN jobs j ON j.id=i.job_id JOIN papers p ON p.id=j.paper_id
                   WHERE p.storage_state='ready' AND p.version_state='ready' AND j.status IN ('queued','running','waiting_retry')
                   AND p.id IN (SELECT paper FROM research_state WHERE outbound & 1) AND i.state IN ('pending','retry_wait') AND i.next_attempt_at<=?
                   ORDER BY i.next_attempt_at,j.id,i.id LIMIT 1""", (time.time(),))
            if item:
                db.execute("UPDATE doi_job_items SET state='running',error_code=NULL,attempt_count=attempt_count+1 WHERE id=?", (item["id"],))
                db.execute(f"UPDATE jobs SET status='running',error_code=NULL,updated_at={NOW} WHERE id=?", (item["job_id"],))
            return item

    async def loop(self):
        await poll_jobs("doi", [(self.claim, self.run)])

    async def run(self, item):
        with connect(self.root) as db:
            paper_id, ref_id = item["paper_id"], item["reference_id"]
            if ref_id is None:
                raw = fetch_one(db, "SELECT * FROM papers WHERE id=?", (paper_id,))
            else:
                raw = fetch_one(db, "SELECT * FROM paper_references WHERE id=?", (ref_id,))
        try:
            entry = paper_input(raw)
            if ref_id is not None and not entry["raw_doi"]:
                entry["raw_doi"] = entry["online_doi"]
            outcome = await self.client.verify(entry)
            if ref_id is not None and (outcome.state == "not_found" or
                    outcome.state == "unconfirmed" and datacite.EXPLICIT_ID.search(entry["raw_citation"])):
                preprint = await self.preprints.verify(entry)
                if preprint.state != "not_found" or outcome.state == "not_found":
                    outcome = preprint
        except asyncio.CancelledError:
            with connect(self.root) as db:
                recover(db, item["job_id"])
            raise
        except crossref.CrossrefError as error:
            self.finish(item, error=error)
        except Exception:
            LOG.error("event=doi_item_failed job_id=%s item_id=%s", item["job_id"], item["id"])
            self.finish(item, error=crossref.CrossrefError("DOI_BAD_RESPONSE"))
        else:
            self.finish(item, outcome)

    def finish(self, item, outcome=None, error=None):
        attempt = item["attempt_count"] + 1
        retryable = error and error.automatic and attempt < self.settings.doi_attempts
        state = "retry_wait" if retryable else "failed" if error else "done"
        due = time.time() + max(2 ** attempt, error.retry_after) if retryable else 0
        code = error.code if error else None
        with connect(self.root, transaction="immediate") as db:
            if state != "retry_wait":
                paper_id, ref_id = item["paper_id"], item["reference_id"]
                save_result(db, paper_id, ref_id, outcome or crossref.Result("failed"), code)
                if ref_id is None and outcome and outcome.doi:
                    check_versions(db, outcome.doi)
                    recheck_target(db, paper_id)
            db.execute("UPDATE doi_job_items SET state=?,next_attempt_at=?,error_code=? WHERE id=?", (state, due, code, item["id"]))
            states = Counter(row[0] for row in db.execute("SELECT state FROM doi_job_items WHERE job_id=?", (item["job_id"],)))
            if states["pending"]:
                status = "running"
            elif states["retry_wait"]:
                status = "waiting_retry"
            elif states["failed"]:
                status = "partial" if states["done"] else "failed"
            else:
                status = "succeeded"
            last = fetch_one(db, "SELECT error_code FROM doi_job_items WHERE job_id=? AND state='failed' ORDER BY id LIMIT 1",
                              (item["job_id"],))
            db.execute(f"UPDATE jobs SET status=?,error_code=?,updated_at={NOW} WHERE id=?",
                       (status, last[0] if last else None, item["job_id"]))
        if code:
            LOG.warning("event=doi_request_failed job_id=%s item_id=%s attempt=%s code=%s", item["job_id"], item["id"], attempt, code)
