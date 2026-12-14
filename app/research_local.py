"""Local classification over a frozen selection, with bounded SQLite writer ownership."""
import logging
import sqlite3
from collections import Counter

from . import research_review as review
from .db import connect, dump, fetch_one, scalar, execute_once, column
from .errors import RequestError
from .research import nodes, require
from .research_scope import MAX_REVIEW, identifiers, resolve

CHUNK = 32
STALE = "论文、案例或体系已变化，请重新分析"


def revisions(db, ids):
    return {row[0]: tuple(row[1:]) for row in db.execute("""
        SELECT s.paper,s.rev,s.epoch,
            (SELECT max(id) FROM research_suggestions WHERE paper=s.paper)
        FROM research_state s WHERE paper IN (SELECT value FROM json_each(?))
        """, (dump(ids),))}


def analyze_selection(root, cmd):
    ids = (resolve(root, cmd["scope"]) if "scope" in cmd else
           identifiers(cmd["papers"]) if "papers" in cmd else None)
    base = cmd["version"]
    with connect(root, transaction="deferred") as db:
        require(review.version(db) == base)
        tree = nodes(db)
        if ids is None:
            ids = column(db, "SELECT paper FROM research_state WHERE mode IN ('open','historic') LIMIT ?", (MAX_REVIEW + 1,))
            require(len(ids) <= MAX_REVIEW, "单批最多 5000 篇，请分批选择。")
        frozen = revisions(db, ids)
    with connect(root) as db:
        run = db.execute("""INSERT INTO research_runs(kind,status,total,binding,version)
            VALUES('local',?,?,?,?)""", ("running" if ids else "succeeded", len(ids),
                                         "本地规则 · 无费用", base)).lastrowid
    totals = Counter()
    try:
        for start in range(0, len(ids), CHUNK):
            batch = ids[start:start + CHUNK]
            with connect(root, transaction="deferred") as db:
                require(review.version(db) == base, STALE)
                case_epoch = scalar(db, "SELECT case_epoch FROM research_preferences")
                prepared = []
                for pid in batch:
                    try:
                        prepared.append(review.local_proposal(db, tree, pid))
                    except RequestError as error:
                        totals[error.error["message"]] += 1
                db.commit()
                db.execute("BEGIN IMMEDIATE")
                require(review.version(db) == base, STALE)
                require(fetch_one(db, "SELECT 1 FROM research_runs WHERE id=? AND status='running' AND revoked=0",
                                   (run,)), "本地分析已停止，已完成的建议仍可审核。")
                cases_unchanged = case_epoch == scalar(db, "SELECT case_epoch FROM research_preferences")
                current = revisions(db, batch)
                for row, key, result, origin in prepared:
                    try:
                        pid = row["id"]
                        require(current.get(pid) == frozen.get(pid), STALE)
                        fresh, _ = review.source(db, pid)
                        require(fresh == row, STALE)
                        if origin == "case" or not result["links"]:
                            require(cases_unchanged, STALE)
                        if origin == "case":
                            require(fetch_one(db, """SELECT 1 FROM research_examples e JOIN research_state s
                                ON e.paper=s.paper JOIN papers p ON p.id=s.paper
                                WHERE e.paper=? AND e.enabled AND e.rev=s.rev AND e.version=?
                                AND s.mode='manual' AND s.automatic=0 AND p.archived_at IS NULL
                                AND p.storage_state='ready' AND p.version_state='ready'""",
                                (result["case_source"], base)), STALE)
                        totals[review.record(db, row, key, result, origin, base)] += 1
                    except RequestError as error:
                        totals[error.error["message"]] += 1
                done = start + len(batch)
                db.execute("UPDATE research_runs SET done=?, status=? WHERE id=?",
                           (done, "succeeded" if done == len(ids) else "running", run))
        return dict(totals)
    except Exception:
        try:
            execute_once(root, """UPDATE research_runs SET status='interrupted', error=?
                    WHERE id=? AND status='running'""", ("本地分析中断，重新分析可复用已生成建议。", run))
        except sqlite3.Error:
            logging.getLogger("workbench").error("event=local_checkpoint_failed run=%d", run)
        raise

