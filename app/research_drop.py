"""Freeze an explicit drag or keyboard assignment before writing any links."""

import time
import uuid
from collections import Counter

from .db import connect, dump, fetch_one, scalar
from .research import target_node, assign, nodes, path, require, state
from .research_mapping import location
from .research_scope import identifiers


def editable(current, tree, key):
    return (not current["automatic"] and current["mode"] not in ("legacy", "hold", "cleared")
            and all(node["id"] not in current["excluded"] for node in path(tree,key)))


def ready(db, paper):
    return fetch_one(db, """SELECT 1 FROM papers WHERE id=? AND storage_state='ready' AND version_state='ready'
        AND archived_at IS NULL""",(paper,))


def proposed(current, key, replace):
    links = [{"topic":link["topic"],"role":link["role"],"terms":link["terms"]} for link in current["links"]]
    selected = next((link for link in links if link["topic"]==key),None)
    core = next((link for link in links if link["role"]=="core"),None)
    if selected and (not replace or selected is core):
        return "duplicate",links
    if not core or replace:
        if core:
            core["role"] = "related"
        if selected:
            selected["role"] = "core"
        else:
            links.append({"topic":key,"role":"core","terms":[]})
        return "replace" if core else "core",links
    links.append({"topic":key,"role":"related","terms":[]})
    return "related",links


def freeze(root, cmd):
    ids = identifiers(cmd.get("papers"),500)
    key, replace = cmd.get("topic"), cmd.get("replace",False)
    require(ids and isinstance(key,str) and type(replace) is bool,"请核对拖放论文和目标。")
    revisions=cmd.get("revisions",{})
    require(isinstance(revisions,dict) and set(revisions)<={str(paper) for paper in ids}
            and all(type(rev) is int and rev>=0 for rev in revisions.values()),"论文修订清单无效。")
    with connect(root, transaction="immediate") as db:
        base = scalar(db, "SELECT max(id) FROM research_versions")
        require(base==cmd["version"],"主题体系已变化，请重新选择。")
        tree = nodes(db)
        target_node(tree,key)
        choices = []
        skipped = []
        counts = Counter()
        for paper in ids:
            outcome = "locked"
            if not ready(db,paper):
                reason = "论文不可整理或已归档。"
            else:
                current = state(db,paper,tree)
                if revisions.get(str(paper),current["rev"])!=current["rev"]:
                    reason = "归属修订已变化，请刷新。"
                elif not editable(current,tree,key):
                    reason = "历史归属、明确未分类或用户排除受保护。"
                else:
                    outcome,links = proposed(current,key,replace)
                    if outcome!="duplicate":
                        choices.append({"paper":paper,"rev":current["rev"],"topic":key,"links":links})
                    reason = "已有该归属。"
            if outcome in ("locked","duplicate"):
                skipped.append({"paper":paper,"reason":reason})
            counts[outcome] += 1
        if not choices:
            return {"id":None,"count":0,"counts":dict(counts),"skipped":skipped}
        ident = uuid.uuid4().hex
        now = int(time.time())
        db.execute("DELETE FROM research_review_plans WHERE expires<?",(now,))
        targets = {"items":choices,"skipped":skipped}
        db.execute("INSERT INTO research_review_plans VALUES(?,?,?,?,?,?)",
                   (ident,location(root),base,"manual-drop",dump(targets),now+600))
        return {"id":ident,"count":len(choices),"counts":dict(counts),"skipped":skipped}


def apply(db, tree, base, batch, item):
    paper,key = item["paper"],item["topic"]
    require(not fetch_one(db, "SELECT 1 FROM research_decisions WHERE batch=? AND paper=?",(batch,paper)),
            "此清单已处理该论文。")
    require(ready(db,paper),"论文状态已变化。")
    target_node(tree,key)
    before = state(db,paper,tree)
    require(before["rev"]==item["rev"] and editable(before,tree,key),"归属已变化或受保护。")
    after = assign(db,tree,base,paper,{"rev":item["rev"],"links":item["links"]})
    db.execute("""INSERT INTO research_decisions(batch,paper,before_json,after_json,action)
        VALUES(?,?,?,?,'manual-drop')""",(batch,paper,dump(before),dump(after)))
