"""Persistent, local review plans. Confirmation only accepts a plan identifier."""
import json
import time
import uuid

from .db import connect, dump, fetch_one, scalar
from .research import require
from .research_mapping import location
from .research_review import pending, review, version
from .research_scope import MAX_REVIEW, resolve

ACTIONS=("accept","edit","reject","replace-recheck","add-related","remove-related")
TTL=86400


def freeze(root,cmd):
    action=cmd["decision"]
    require(action in ACTIONS,"不支持该审核操作。")
    papers=set(resolve(root,cmd["scope"])) if "scope" in cmd else None
    with connect(root, transaction="immediate") as db:
        base=version(db)
        require(base==cmd["version"],"体系已变化，请重新选择。")
        suggestions={item["id"]:item for item in pending(db) if papers is None or item["paper"] in papers}
        if papers is None:
            supplied=cmd["items"]
        else:
            choice={k:v for k,v in cmd.get("choice",{}).items() if k in ("links","topic")}
            supplied=[item|choice for item in suggestions.values()]
        require(isinstance(supplied,list) and 0<len(supplied)<=MAX_REVIEW,"没有可冻结的审核项目。")
        selected={}
        for item in supplied:
            expected=suggestions.get(item.get("id"))
            require(expected and item.get("paper")==expected["paper"] and item.get("generation")==expected["generation"],
                    "所选建议已变化，请重新选择。")
            require(expected["paper"] not in selected,"清单含重复论文。")
            clean={key:expected[key] for key in ("id","paper","generation")}
            if action in ("edit","replace-recheck"):
                links=item.get("links")
                require(isinstance(links,list) and 0<len(links)<=11,"请确认归属目标。")
                clean["links"]=[{key:link[key] for key in ("topic","role","terms") if key in link} for link in links]
            elif action in ("add-related","remove-related"):
                require(isinstance(item.get("topic"),str),"请确认关联目标。")
                clean["topic"]=item["topic"]
            selected[expected["paper"]]=clean
        require(action!="replace-recheck" or len(selected)==1,"只读重评需逐篇确认。")
        now=int(time.time())
        db.execute("DELETE FROM research_review_plans WHERE expires<?",(now,))
        ident=uuid.uuid4().hex
        db.execute("INSERT INTO research_review_plans VALUES(?,?,?,?,?,?)",
                   (ident,location(root),base,action,dump(list(selected.values())),now+TTL))
        return {"id":ident,"decision":action,"version":base,"count":len(selected),"papers":list(selected)}


def submit(root,ident):
    with connect(root) as db:
        row=fetch_one(db, "SELECT * FROM research_review_plans WHERE id=? AND location=? AND expires>?",
                       (ident,location(root),int(time.time())))
        require(row,"该审核清单已过期或属于另一文献库。")
        targets=json.loads(row["targets"])
        if isinstance(targets,list):
            targets={"items":targets,"skipped":[]}
        args={"version":row["scheme"],"decision":row["decision"],"items":targets["items"],"token":ident}
    result=review(root,args)
    result["skipped"]=targets["skipped"]+result["skipped"]
    return result


def recent(root,db):
    from .research_review import digest
    rows=db.execute("""SELECT id,decision,scheme,
        CASE json_type(targets) WHEN 'object' THEN json_array_length(targets,'$.items')
        ELSE json_array_length(targets) END AS count FROM research_review_plans
        WHERE expires>? AND location=? AND scheme=? ORDER BY rowid DESC""",
        (int(time.time()),location(root),version(db)))
    results=[]
    for row in rows:
        review_row=fetch_one(db, "SELECT id,undone FROM research_reviews WHERE token=?",
                              (digest(["research-review",row["id"]]),))
        if (review_row and review_row["undone"]) or (row["decision"]=="manual-drop" and not review_row):
            continue
        applied=scalar(db, "SELECT count(*) FROM research_decisions WHERE batch=?",(review_row["id"],)) if review_row else 0
        if applied<row["count"]:
            results.append(dict(row)|{"applied":applied})
            if len(results)==10: break
    return results
