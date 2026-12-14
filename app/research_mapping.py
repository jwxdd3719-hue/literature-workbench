"""User-driven, restartable historical mapping and reversal."""
import sqlite3
import uuid
from collections import Counter

from .db import dump, fetch_all, fetch_one, scalar
from .errors import RequestError
from .research import target_node, require
from .research_review import apply_legacy_one, digest, undo_one

SEGMENT_SIZE = 500
MAX_SELECTION = 5000


def location(root):
    return digest(str(root.resolve()))


def receipt(db, job):
    rows = fetch_all(db, """SELECT paper,outcome,reason FROM research_mapping_items
                         WHERE batch=? ORDER BY paper""", (job["review"],))
    counts = dict(Counter(row["outcome"] for row in rows))
    return {"id": job["public_id"], "batch": job["review"], "phase": job["phase"], "cursor": job["cursor"],
            "scheme": job["scheme"], "total": len(rows), "counts": counts,
            "exceptions": [dict(row) for row in rows if row["reason"]]}


def history(db, root):
    return [receipt(db, row) for row in db.execute("""SELECT * FROM research_mapping_batches
        WHERE location=? ORDER BY review DESC LIMIT 20""", (location(root),))]


def start(db, root, tree, base, cmd):
    selection = cmd["papers"]
    require(isinstance(selection, list) and 1 <= len(selection) <= MAX_SELECTION, "请选择 1 至 5000 篇论文。")
    require(all(type(row["id"]) is int and 0 < row["id"] < 2**63 and type(row["rev"]) is int
                and row["rev"] >= 0 for row in selection), "映射清单无效。")
    selected = {row["id"]: row["rev"] for row in selection}
    require(len(selected) == len(selection), "映射清单含重复论文。")
    nonce, category, topic = cmd["token"], cmd["category"], cmd["topic"]
    require(isinstance(nonce, str) and 1 <= len(nonce) <= 120)
    folder = location(root)
    key = digest(["historical-mapping", folder, nonce])
    payload = digest([base, category, topic, sorted(selected.items())])
    prior = fetch_one(db, """SELECT m.*,r.request_digest FROM research_mapping_batches m
                          JOIN research_reviews r ON r.id=m.review WHERE r.token=?""", (key,))
    if prior:
        require(prior["request_digest"] == payload, "此令牌已用于其他映射清单。")
        return receipt(db, prior)
    target_node(tree, topic)
    require(fetch_one(db, "SELECT 1 FROM categories WHERE id=?", (category,)), "旧分类不存在。")
    review = db.execute("""INSERT INTO research_reviews(token,action,request_digest)
                           VALUES(?,'legacy-segmented',?)""", (key, payload)).lastrowid
    job_id = uuid.uuid4().hex
    db.execute("""INSERT INTO research_mapping_batches(review,public_id,location,scheme,category,topic)
                  VALUES(?,?,?,?,?,?)""", (review, job_id, folder, base, category, topic))
    eligible = {row["id"]: row for row in db.execute("""SELECT p.id,s.rev,s.epoch FROM papers p
        JOIN research_state s ON s.paper=p.id WHERE p.id IN (SELECT value FROM json_each(?))
        AND p.category_id=? AND p.storage_state='ready' AND p.version_state='ready'
        AND p.archived_at IS NULL AND s.mode='legacy'""", (dump(list(selected)), category))}
    for paper, rev in selected.items():
        actual = eligible.get(paper)
        ok = actual is not None and actual["rev"] == rev
        db.execute("""INSERT INTO research_mapping_items(batch,paper,revision,epoch,outcome,reason)
            SELECT ?,id,?,?,?,? FROM papers WHERE id=?""",
            (review, rev, actual["epoch"] if ok else 0, "pending" if ok else "conflict",
             None if ok else "论文状态或修订已变化", paper))
    require(scalar(db, "SELECT count(*) FROM research_mapping_items WHERE batch=?", (review,))
            == len(selected), "清单中的论文已不存在，请重新选择。")
    return receipt(db, fetch_one(db, "SELECT * FROM research_mapping_batches WHERE review=?", (review,)))


def advance(db, root, tree, base, cmd):
    action = cmd["action"]
    require(type(cmd.get("cursor")) is int and cmd["cursor"] >= 0, "批次进度无效。")
    job = fetch_one(db, "SELECT * FROM research_mapping_batches WHERE public_id=? AND location=?",
                     (cmd["id"], location(root)))
    require(job, "找不到当前文献库的批次。")
    if job["cursor"] != cmd.get("cursor") or job["phase"] == "undone":
        return receipt(db, job)
    review, phase = job["review"], job["phase"]
    if action == "map-undo":
        require(phase == "apply", "本批已开始撤销。")
        db.execute("UPDATE research_mapping_batches SET phase='undo',cursor=cursor+1 WHERE review=?", (review,))
        db.execute("""UPDATE research_mapping_items SET outcome='cancelled',reason='用户已撤销本批'
                      WHERE batch=? AND outcome IN ('pending','failed')""", (review,))
    else:
        if phase == "apply":
            require(base == job["scheme"], "体系版本已改变。可撤销已完成项，再重新选择映射。")
        if action == "map-retry":
            old, new = ("failed","pending") if phase == "apply" else ("undo-failed","applied")
            db.execute("""UPDATE research_mapping_items SET outcome=?,reason=NULL WHERE batch=? AND outcome=?""",
                       (new, review, old))
        process_segment(db, tree, job, phase)
        db.execute("UPDATE research_mapping_batches SET cursor=cursor+1 WHERE review=?", (review,))
    if (phase == "undo" or action == "map-undo") and not fetch_one(db, """SELECT 1 FROM research_mapping_items
            WHERE batch=? AND outcome IN ('applied','undo-failed') LIMIT 1""", (review,)):
        db.execute("UPDATE research_mapping_batches SET phase='undone' WHERE review=?", (review,))
        db.execute("UPDATE research_reviews SET undone=1 WHERE id=?", (review,))
    return receipt(db, fetch_one(db, "SELECT * FROM research_mapping_batches WHERE review=?", (review,)))


def process_segment(db, tree, job, phase):
    review = job["review"]
    undo = phase == "undo"
    items = fetch_all(db, """SELECT paper,revision,epoch FROM research_mapping_items
                          WHERE batch=? AND outcome=? ORDER BY paper LIMIT ?""",
                       (review, "applied" if undo else "pending", SEGMENT_SIZE))
    for item in items:
        paper = item["paper"]
        db.execute("SAVEPOINT mapping_item")
        outcome, reason = ("reversed" if undo else "applied"), None
        try:
            current = fetch_one(db, "SELECT epoch FROM research_state WHERE paper=?", (paper,))
            require(current and item["epoch"] == current["epoch"], "论文版本已变化")
            if undo:
                decision = fetch_one(db, """SELECT * FROM research_decisions WHERE batch=? AND paper=? AND NOT reversed""",
                                      (review, paper))
                require(decision)
                undo_one(db, tree, decision)
            else:
                apply_legacy_one(db, tree, job["scheme"], review, job["category"], job["topic"],
                                 paper, item["revision"])
        except (RequestError, sqlite3.IntegrityError) as error:
            db.execute("ROLLBACK TO mapping_item")
            if isinstance(error, RequestError):
                outcome, reason = ("kept" if undo else "conflict"), error.error["message"]
            else:
                outcome, reason = ("undo-failed" if undo else "failed"), "数据库未接受该项，可重试"
        finally:
            db.execute("RELEASE mapping_item")
        db.execute("UPDATE research_mapping_items SET outcome=?,reason=? WHERE batch=? AND paper=?",
                   (outcome, reason, review, paper))
