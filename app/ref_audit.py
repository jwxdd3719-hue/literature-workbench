"""Persistent per-paper audit, with independent checkpoints and append-only publication."""

import asyncio
import json
import logging
from datetime import UTC, datetime
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, Field

from .worker_lifecycle import cancel_and_drain, claim_local, local_operation
from . import citations, crossref, datacite
from . import ref_rules as rules
from .db import connect, dump, fetch_one, scalar, execute_once, fetch_dicts
from .errors import RequestError, invalid_if
from .imports import run_pdf
from .model_client import ModelError, model_error_data, reasoning_view
from .model_connections import settings_binding, task_settings

LABELS = {
    "queued": "排队中",
    "running": "审核中",
    "split": "检查粘连",
    "merge": "核对重复",
    "doi": "补查子条目 DOI",
    "attention": "待确认",
    "succeeded": "已完成",
    "failed": "失败",
    "configuration": "待配置模型",
    "superseded": "输入已变更",
}
ACTIVE = ("queued", "running")


class Selection(BaseModel):
    paper_ids: list[int] = Field(min_length=1, max_length=50)
    preview: bool = False


class Decision(BaseModel):
    version: int
    key: str = ""
    choice: Literal["accept", "keep", "reset"]


def raw_rows(db, pid):
    return fetch_dicts(db, "SELECT * FROM paper_references WHERE source_paper_id=? ORDER BY ordinal", (pid,))


def latest(db, pid):
    return fetch_one(db, "SELECT * FROM ref_versions WHERE paper_id=? ORDER BY id DESC LIMIT 1", (pid,))


def current(db, pid):
    return fetch_one(db, "SELECT * FROM ref_runs WHERE paper_id=? ORDER BY id DESC LIMIT 1", (pid,))


def fingerprint(rows):
    return rules.signature(
        [
            rules.RULES,
            [
                {
                    k: v
                    for k, v in row.items()
                    if k not in ("doi_checked_at", "target_paper_id", "match_state", "match_basis")
                }
                for row in rows
            ],
        ]
    )


def enqueue(db, pid, settings):
    if not (rows := raw_rows(db, pid)):
        return None
    key = fingerprint(rows)
    last = current(db, pid)
    state = "queued" if settings.model_configured else "configuration"
    if last and last["state"] in ACTIVE:
        return last["id"]
    if last and last["fingerprint"] == key:
        if last["state"] in ("failed", "configuration"):
            db.execute(
                """UPDATE ref_runs SET state=?,error=NULL,model=CASE WHEN model_binding IS NULL THEN ? ELSE model END,
                   model_binding=coalesce(model_binding,?) WHERE id=?""",
                (state, settings.model_name, settings_binding(settings), last["id"]))
        return last["id"]
    return db.execute(
        """INSERT INTO ref_runs(paper_id,fingerprint,input_json,model,state,model_binding)
        VALUES(?,?,?,?,?,?)""",
        (pid, key, dump(rows), settings.model_name, state, settings_binding(settings))).lastrowid


def submit(settings, body):
    try:
        reasoning = reasoning_view(settings, "Boundaries") if settings.model_configured else None
    except ModelError as exc:
        raise RequestError(409, exc.code, model_error_data(exc.code)["message"]) from None
    ids = list(dict.fromkeys(body.paper_ids))
    with connect(settings.data_dir, transaction="immediate") as db:
        total, jobs, skipped = 0, [], 0
        for pid in ids:
            if not fetch_one(db, f"SELECT id FROM papers WHERE id=? AND {citations.VISIBLE}", (pid,)):
                raise RequestError(409, "VERSION_UNAVAILABLE", "请先确认论文版本。")
            count = scalar(db, "SELECT count(*) FROM paper_references WHERE source_paper_id=?", (pid,))
            total += count
            if not count:
                skipped += 1
            elif not body.preview:
                jobs.append(enqueue(db, pid, settings))
    return {
        "papers": len(ids),
        "references": total,
        "skipped": skipped,
        "model": settings.model_name if settings.model_configured else LABELS["configuration"],
        "reasoning": reasoning,
        "jobs": jobs,
    }


def fresh_refs(root, path):
    tmp = root / "staging" / (uuid4().hex + ".json")
    try:
        run_pdf("references", path, tmp, 120)
        return json.loads(tmp.read_text(encoding="utf8"))
    finally:
        tmp.unlink(missing_ok=True)


def choices(db, pid):
    return dict(db.execute("SELECT evidence,choice FROM ref_choices WHERE paper_id=?", (pid,)))


def rebuild(db, run, split_only=False):
    pid = run["paper_id"]
    saved = choices(db, pid)
    data = json.loads(run["input_json"])
    props, groups, verified, fresh = [], [], {}, []
    for stage, value in db.execute(
        "SELECT stage,response FROM ref_calls WHERE run_id=? AND response IS NOT NULL ORDER BY id", (run["id"],)):
        value = json.loads(value)
        if stage == "split":
            props.extend(value["changes"])
        elif stage == "merge":
            groups.extend(value["groups"])
        elif stage == "doi":
            verified.update(value)
        elif stage == "layout":
            fresh = value
    rows, changes = rules.split_rows(data, props, fresh, saved)
    for r in rows:
        r.update(verified.get(r["uid"], {}))
    if split_only:
        return rows, changes
    valid = {r["uid"] for r in rows}
    groups = [g for g in groups if set(g["ids"]) <= valid]
    result, merges = rules.merge_rows(rows, groups, saved)
    return result, changes + merges


def publish(db, run, action, restore=None):
    pid = run["paper_id"]
    previous = latest(db, pid)
    if restore is not None:
        rows = json.loads(restore["rows_json"] if restore else run["input_json"])
        changes = json.loads(restore["changes_json"]) if restore else []
    else:
        rows, changes = rebuild(db, run)
    for i, r in enumerate(rows, 1):
        r.setdefault("uid", str(r["id"]))
        r["ordinal"] = i
    db.execute(
        """INSERT INTO ref_versions(paper_id,run_id,parent,rows_json,changes_json,action)
        VALUES(?,?,?,?,?,?)""",
        (pid, run["id"], previous["id"] if previous else None, dump(rows), dump(changes), action))
    state = "attention" if any(c["choice"] == "pending" for c in changes) else "succeeded"
    db.execute("UPDATE ref_runs SET state=?,error=NULL WHERE id=?", (state, run["id"]))


def decide(root, pid, body):
    with connect(root, transaction="immediate") as db:
        version, run = latest(db, pid), current(db, pid)
        if (
            not version
            or version["id"] != body.version
            or version["run_id"] != run["id"]
            or run["state"] in ACTIVE
        ):
            raise RequestError(409, "STALE_REFS", "书目已更新，请刷新后再操作。")
        changes = json.loads(version["changes_json"])
        reset = body.choice == "reset"
        selected = [c for c in changes if reset or c["key"] == body.key]
        if not selected or any(
            c["kind"] == "split" and not c["cuts"] and body.choice == "accept" for c in selected
        ):
            raise RequestError(409, "INVALID_CHANGE", "没有可应用的建议。")
        for c in selected:
            db.execute(
                "INSERT OR REPLACE INTO ref_choices VALUES(?,?,?)",
                (pid, c["key"], "keep" if reset else body.choice))
        if reset:
            old = fetch_one(db,
                "SELECT * FROM ref_versions WHERE paper_id=? AND run_id<>? ORDER BY id DESC LIMIT 1",
                (pid, run["id"]))
            publish(db, run, "恢复本次审核前", old or False)
        else:
            action = "确认" if body.choice == "accept" else "撤销或保留"
            c = selected[0]
            publish(
                db,
                run,
                action
                + {"merge": "合并", "split": "拆分", "margin": "排除杂项"}[c["kind"]]
                + " · "
                + ", ".join(c["members"]),
            )
    return {"saved": True}


def effective(db, pid):
    if not (version := latest(db, pid)):
        return None
    rows = json.loads(version["rows_json"])
    for r in rows:
        target, state, basis = citations.resolve(db, r)
        r.update(target_paper_id=target, match_state=state, match_basis=basis, target_title=None)
        if target:
            r["target_title"] = scalar(db, "SELECT title FROM papers WHERE id=?", (target,))
    return rows


def report(db, pid):
    if not (run := current(db, pid)):
        return None
    version = latest(db, pid)
    history = fetch_dicts(db, "SELECT id,action,created_at FROM ref_versions WHERE paper_id=? ORDER BY id DESC", (pid,))
    usage = fetch_dicts(db, """SELECT model,stage,source,count(*) calls,sum(tokens_in) tokens_in,
        sum(tokens_out) tokens_out,sum(total) total,
        CASE WHEN count(reasoning_tokens)=count(*) THEN sum(reasoning_tokens) END reasoning_tokens,
        reasoning_parameters FROM ref_calls WHERE run_id=? AND source<>'cache' AND stage IN ('split','merge')
        GROUP BY model,stage,source,reasoning_parameters""",
            (run["id"],))
    changes = json.loads(version["changes_json"]) if version else []
    applied = [c for c in changes if c["choice"] in ("auto", "accept")]
    return {
        "state": run["state"],
        "stage": LABELS[run["stage"]],
        "label": LABELS[run["state"]],
        "done": run["done"],
        "total": run["total"],
        "model": run["model"],
        "binding": json.loads(run["model_binding"]) if run["model_binding"] else None,
        "error": run["error"],
        "usage": usage,
        "history": history,
        "changes": changes,
        "version": version["id"] if version and version["run_id"] == run["id"] else None,
        "splits": sum(c["kind"] == "split" for c in applied),
        "children": sum(len(c.get("children", [])) for c in applied),
        "merges": sum(c["kind"] == "merge" for c in applied),
        "pending": sum(c["choice"] == "pending" for c in changes),
    }


class Worker:
    def __init__(self, settings, model, verifier, *, catalog=None):
        self.settings, self.root, self.model, self.verifier = settings, settings.data_dir, model, verifier
        self.catalog = catalog
        self.task = None

    def start(self):
        execute_once(self.root, "UPDATE ref_runs SET state='queued' WHERE state='running'")
        self.task = asyncio.create_task(self.loop())

    async def close(self):
        await cancel_and_drain(self.task)

    def claim(self):
        return execute_once(self.root, """UPDATE ref_runs SET state='running' WHERE id=(SELECT id FROM ref_runs
                WHERE state='queued' ORDER BY id LIMIT 1) RETURNING *""")

    async def loop(self):
        while True:
            run = await claim_local(self.claim)
            if not run:
                await asyncio.sleep(0.4)
                continue
            try:
                await self.process(run)
                continue
            except ModelError as e:
                message = (model_error_data(e.code) or {}).get("message", "模型请求失败")
            except crossref.CrossrefError:
                message = "子条目 DOI 核验失败，请重试。"
            except ValueError:
                message = "模型返回的编号或切点无效，请重试。"
            except Exception:  # noqa: BLE001 - keep the next paper runnable after a local failure
                logging.getLogger("workbench").error("event=audit_failed run=%d", run["id"])
                message = "书目审核中断，请重试。"
            execute_once(self.root, "UPDATE ref_runs SET state='failed',error=? WHERE id=?", (message, run["id"]))

    async def checkpoint(self, run, stage, data, make):
        key = rules.signature([rules.RULES, stage, data])
        with connect(self.root) as db:
            cached = fetch_one(db,
                """SELECT response FROM ref_calls WHERE run_id=? AND stage=? AND signature=?
                AND response IS NOT NULL""",
                (run["id"], stage, key))
            if cached:
                return json.loads(cached[0])
            # A stale input may have changed just one batch. Reuse unchanged evidence for this paper only.
            previous = fetch_one(db,
                """SELECT response FROM ref_calls c JOIN ref_runs a ON c.run_id=a.id
                WHERE a.paper_id=? AND c.stage=? AND c.signature=? AND response IS NOT NULL
                AND c.model=? ORDER BY c.id DESC LIMIT 1""",
                (run["paper_id"], stage, key, run["model"]))
            if previous:
                db.execute(
                    """INSERT INTO ref_calls(run_id,stage,signature,model,response,source)
                         VALUES(?,?,?,?,?,'cache')""",
                    (run["id"], stage, key, run["model"], previous[0]))
                return json.loads(previous[0])
            if stage in {"split", "merge"} and fetch_one(db, """SELECT 1 FROM ref_calls
                    WHERE run_id=? AND stage=? AND signature=? AND response IS NULL
                    AND coalesce(error_code,'') NOT IN ('MODEL_RATE_LIMITED','MODEL_AUTH','MODEL_REASONING',
                                                         'MODEL_NOT_FOUND','MODEL_QUOTA','MODEL_CONFIG_REQUIRED')""",
                    (run["id"], stage, key)):
                raise ModelError("MODEL_UNKNOWN")
            call = db.execute(
                "INSERT INTO ref_calls(run_id,stage,signature,model) VALUES(?,?,?,?)",
                (run["id"], stage, key, run["model"])).lastrowid

        def usage(u):
            execute_once(self.root, """UPDATE ref_calls SET tokens_in=?,tokens_out=?,total=?,source=?,
                       reasoning_tokens=?,reasoning_parameters=? WHERE id=?""",
                    (u.input_tokens, u.output_tokens, u.total_tokens, u.source, u.reasoning_tokens,
                     dump(u.reasoning_parameters), call))

        try:
            result = await make(usage)
        except ModelError as exc:
            execute_once(self.root, "UPDATE ref_calls SET error_code=? WHERE id=?", (exc.code, call))
            raise
        execute_once(self.root, "UPDATE ref_calls SET response=? WHERE id=?", (dump(result), call))
        return result

    async def batches(self, run, stage, batches, rows, settings):
        prompt, schema = (rules.SPLIT, rules.Boundaries) if stage == "split" else (rules.DEDUPE, rules.Duplicates)
        batches = list(batches)
        for i, data in enumerate(batches):
            execute_once(self.root, "UPDATE ref_runs SET stage=?,done=?,total=? WHERE id=?", (stage, i, len(batches), run["id"]))

            async def ask(usage, data=data):
                result = rules.validate(
                    stage,
                    data,
                    await self.model.complete(prompt, data, schema, settings=settings, record_usage=usage,
                                              max_output_tokens=4096),
                )
                if stage == "split":
                    rules.split_rows(rows, result["changes"], [], {})
                return result

            await self.checkpoint(run, stage, data, ask)
            execute_once(self.root, "UPDATE ref_runs SET done=? WHERE id=?", (i + 1, run["id"]))

    async def verify(self, row):
        entry = citations.paper_input(row)
        outcome = await self.verifier.client.verify(entry)
        if (
            outcome.state == "not_found"
            or outcome.state == "unconfirmed"
            and datacite.EXPLICIT_ID.search(entry["raw_citation"])
        ):
            alt = await self.verifier.preprints.verify(entry)
            if alt.state != "not_found" or outcome.state == "not_found":
                outcome = alt
        return {
            row["uid"]: {
                "doi_state": outcome.state,
                "verified_doi": outcome.doi,
                "doi_source": outcome.source,
                "doi_checked_at": datetime.now(UTC).isoformat(),
            }
        }

    async def process(self, run):
        pid = run["paper_id"]
        settings = task_settings(self.catalog, self.settings, run["model_binding"])
        with connect(self.root) as db:
            path = fetch_one(db, f"SELECT pdf_relpath,sha256 FROM papers WHERE id=? AND {citations.VISIBLE}", (pid,))
            invalid_if(not path)
            if fingerprint(raw_rows(db, pid)) != run["fingerprint"]:
                db.execute("UPDATE ref_runs SET state='superseded' WHERE id=?", (run["id"],))
                enqueue(db, pid, settings)
                return
            if not settings.model_configured or settings.model_name != run["model"]:
                db.execute("UPDATE ref_runs SET state='configuration' WHERE id=?", (run["id"],))
                return
        source = (self.root / path[0]).resolve()
        invalid_if(not source.is_relative_to((self.root / "pdfs").resolve()))
        rows = json.loads(run["input_json"])
        fresh = await self.checkpoint(
            run, "layout", path[1], lambda _: local_operation(fresh_refs, self.root, source)
        )
        await self.batches(run, "split", rules.split_batches(rows, fresh), rows, settings)
        with connect(self.root) as db:
            split, _ = rebuild(db, run, split_only=True)
        needs_doi = [row for row in split if "slice" in row and row["doi_state"] == "pending"]
        if settings.doi_enabled:
            for n, row in enumerate(needs_doi):
                execute_once(self.root, "UPDATE ref_runs SET stage='doi',done=?,total=? WHERE id=?", (n, len(needs_doi), run["id"]))
                row.update(
                    (
                        await self.checkpoint(
                            run, "doi", [row["uid"], rules.evidence(row)], lambda _, row=row: self.verify(row)
                        )
                    )[row["uid"]]
                )
        await self.batches(run, "merge", rules.compare_batches(split), split, settings)
        with connect(self.root, transaction="immediate") as db:
            if fingerprint(raw_rows(db, pid)) != run["fingerprint"]:
                db.execute("UPDATE ref_runs SET state='superseded' WHERE id=?", (run["id"],))
                enqueue(db, pid, settings)
                return
            publish(db, run, "两轮审核提交")
