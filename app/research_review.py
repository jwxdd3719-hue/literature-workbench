"""Versioned proposals and reversible human decisions. No network side effects."""
import hashlib
import json
import re
import sqlite3
from collections import Counter

from .db import connect, dump, fetch_all, fetch_one, scalar, execute_once
from .errors import RequestError
from .organization import name_key
from .research import assign, nodes, path, require, state
from . import research_refusals as refusals


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False).encode()).hexdigest()


def version(db):
    return scalar(db, "SELECT max(id) FROM research_versions")


def words(value):
    return [name_key(w) for w in re.split("[,，、;；\n]",str(value)) if w.strip()]


VERIFYING = """EXISTS(SELECT 1 FROM doi_job_items d JOIN jobs j ON j.id=d.job_id
    WHERE j.paper_id=p.id AND d.reference_id IS NULL AND d.state IN ('pending','running','retry_wait'))"""
RETRIEVING = """EXISTS(SELECT 1 FROM agent_tasks WHERE paper_id=p.id AND role='retrieval' AND state IN ('queued','running'))"""


def source(db, pid, abstract=False, *, recheck=False):
    row = fetch_one(db, f"""SELECT p.id,p.sha256,p.title,p.author_keywords_json,p.doi_key,p.verified_doi,p.doi_state,
        s.mode,s.rev,s.epoch,s.metadata,{VERIFYING} AS verifying,{RETRIEVING} AS retrieving
        FROM papers p JOIN research_state s ON p.id=s.paper
        WHERE p.id=? AND storage_state='ready' AND version_state='ready' AND archived_at IS NULL""", (pid,))
    require(row, "论文未就绪或已归档")
    require(row["mode"] in ("open","historic") or recheck and row["mode"]=="manual","人工保护或历史分类")
    require(not row["verifying"], "正在核验论文版本")
    require(not row["retrieving"], "检索尚未完成")
    if row["doi_key"] or row["verified_doi"]:
        decision=fetch_one(db, "SELECT decision FROM import_files WHERE paper_id=? ORDER BY id DESC LIMIT 1",(pid,))
        if not decision or decision[0]!="keep_separate":
            require(row["doi_state"]=="verified","DOI 版本待核实")
            require(not fetch_one(db, """SELECT 1 FROM papers WHERE id<? AND verified_doi=? AND version_state='ready'""",
                                   (pid,row["verified_doi"])),"相同 DOI 尚未裁决")
    return row, bibliographic_fields(db,row,abstract)


def bibliographic_fields(db,row,abstract):
    override=json.loads(row["metadata"])
    fields=dict(title=override.get("title",row["title"] or ""),
                author_keywords=override.get("author_keywords",json.loads(row["author_keywords_json"] or "[]")))
    if abstract:
        original=override.get("abstract")
        if original is None:
            unit=fetch_one(db, """SELECT original_text FROM source_units WHERE paper_id=? AND kind='abstract'
                              AND parse_state='ready' ORDER BY id LIMIT 1""",(row["id"],))
            original=unit[0] if unit else None
        if original:
            fields["abstract"]=original[:1600]
    return fields


def candidates(db,tree,pid,fields,*,model=False):
    excluded={r[0] for r in db.execute("SELECT node FROM research_exclusions WHERE paper=?",(pid,))}
    if model:
        excluded.update(key[5:] for key in refusals.blocked(db,pid) if key.startswith("node:"))
    text=name_key(" ".join([fields["title"],*fields["author_keywords"],fields.get("abstract","")]))
    accepted={}
    for key,n in tree.items():
        chain=path(tree,key)
        if not n["level"] or any(not x["active"] or x["id"] in excluded for x in chain):
            continue
        if any(w in text for x in chain for w in words(x["attrs"].get("排除词",""))):
            continue
        if chain[0]["attrs"].get("参与分类",True) is False: continue
        accepted[key]=n
    return accepted,text


def local(tree,candidates,text):
    scores,terms={},{}
    for key,n in candidates.items():
        matches=[w for w in [n["norm"],*words(n["attrs"].get("包含词","")),*words(n["attrs"].get("别名","")),
                              *words(n["attrs"].get("英文名",""))] if w in text]
        if not matches: continue
        if n["level"]==3:
            terms.setdefault(n["parent"],[]).append(key)
        else:
            scores[key]=max(matches,key=len)
    for key in list(scores):
        scores.pop(tree[key]["parent"],None)
    links=[dict(topic=k,role="core" if len(scores)==1 else "related",terms=terms.get(k,[])) for k in scores]
    if not links: return dict(links=[],reason="未命中明确的本地规则，请补充题录或人工判断。",match=None)
    return dict(links=links,reason="题名或作者关键词命中 "+"、".join(scores.values()),match=None)


def inputs(db,tree,pid,binding="local",abstract=False,*,recheck=False):
    row,fields=source(db,pid,abstract,recheck=recheck)
    choices,text=candidates(db,tree,pid,fields,model=binding!="local")
    require(choices,"无可用主题")
    key=digest([scalar(db, "SELECT uuid FROM research_identity"),pid,row["sha256"],row["epoch"],
                fields,row["metadata"],version(db),sorted(choices),binding,"topic-v1"])
    return row,fields,choices,text,key


def record(db,row,key,result,origin,base):
    pid=row["id"]
    signature_fields=[pid,row["sha256"],row["metadata"],row["title"],row["author_keywords_json"],
                      sorted((l["role"],l["topic"],sorted(l["terms"])) for l in result["links"])]
    if result.get("proposals"):
        signature_fields.append(sorted((p["level"],p["parent"] or "",name_key(p["name"])) for p in result["proposals"]))
    signature=digest(signature_fields)
    if fetch_one(db, "SELECT 1 FROM research_refusals WHERE paper=? AND signature=?",(pid,signature)):
        return "rejected"
    filtered=refusals.visible(result,refusals.blocked(db,pid))
    if result["links"] and not filtered["links"] and not filtered.get("proposals"):
        return "rejected"
    if fetch_one(db, "SELECT 1 FROM research_suggestions WHERE fingerprint=? AND status<>'stale'",(key,)):
        return "reused"
    status="pending" if result["links"] else "insufficient"
    if (origin=="local" and len(result["links"])>1 or result.get("classification") in {"ambiguous","no_fit"}
            or result.get("recheck")):
        status="conflict"
    db.execute("""UPDATE research_suggestions SET status='superseded',generation=generation+1 WHERE paper=?
                  AND status IN ('pending','insufficient','conflict')""",(pid,))
    db.execute("""INSERT INTO research_suggestions(paper,fingerprint,signature,version,rev,epoch,status,origin,result)
        VALUES(?,?,?,?,?,?,?,?,?)""",(pid,key,signature,base,row["rev"],row["epoch"],status,origin,dump(result)))
    return status


def local_proposal(db, tree, pid):
    row,fields,choices,text,key=inputs(db,tree,pid)
    result=local(tree,choices,text)
    origin="local"
    if not result["links"]:
        from .research_insights import similar
        if (match := similar(db,row,choices)):
            origin="case"
            result=match
            key=digest([key,scalar(db, "SELECT case_epoch FROM research_preferences")])
    return row, key, result, origin


def analyze(db,ids,tree,base):
    counts=Counter()
    for pid in dict.fromkeys(ids):
        try:
            proposal = local_proposal(db, tree, pid)
            counts[record(db, *proposal, base)] += 1
        except RequestError as error:
            counts[error.error["message"]]+=1
    return dict(counts)


def pending(db,pid=None):
    rows=fetch_all(db, """SELECT a.*,p.title FROM research_suggestions a JOIN papers p ON p.id=a.paper
         WHERE a.status IN ('pending','conflict','insufficient') AND (? IS NULL OR a.paper=?)
         AND p.version_state='ready' AND p.storage_state='ready' AND p.archived_at IS NULL ORDER BY a.id DESC""",(pid,pid))
    if not rows: return []
    tree=nodes(db)
    excluded = refusals.blocked_by_paper(db, {row["paper"] for row in rows})
    items = [suggestion_view(row, excluded.get(row["paper"], ())) for row in rows]
    return [item|{"reject_targets":refusals.targets(tree,item)} for item in items]


def suggestion_view(row,excluded=()):
    result=refusals.visible(json.loads(row["result"]),excluded)
    fields={k:result[k] for k in ("links","classification","alternatives","proposals","recheck") if k in result}
    status="insufficient" if row["status"]=="pending" and not fields.get("links") else row["status"]
    return dict(id=row["id"],paper=row["paper"],title=row["title"],status=status,origin=row["origin"],
                generation=row["generation"],rev=row["rev"],**fields)


def historical_suggestions(db,pid):
    return [suggestion_view(row) for row in db.execute("""SELECT a.*,p.title
        FROM research_suggestions a JOIN papers p ON p.id=a.paper WHERE a.paper=? AND a.origin='model'
        AND a.status NOT IN ('pending','conflict','insufficient') ORDER BY a.id DESC LIMIT 20""",(pid,))]


def apply_one(db,tree,base,batch,item,action):
    if action=="manual-drop":
        from .research_drop import apply
        return apply(db,tree,base,batch,item)
    suggestion=fetch_one(db, """SELECT * FROM research_suggestions WHERE id=? AND generation=? AND version=?
        AND status IN ('pending','conflict','insufficient')""",(item["id"],item["generation"],base))
    require(suggestion)
    pid=suggestion["paper"]
    require(pid==item["paper"])
    result=json.loads(suggestion["result"])
    visible=refusals.visible(result,refusals.blocked(db,pid))
    recheck=result.get("recheck",False)
    row,_=source(db,pid,recheck=recheck)
    require(row["rev"]==suggestion["rev"] and row["epoch"]==suggestion["epoch"])
    before=state(db,pid,tree)
    if action=="reject":
        db.execute("INSERT INTO research_refusals VALUES(?,?,?)",(pid,suggestion["signature"],batch))
        refusals.reject(db,pid,refusals.targets(tree,visible),batch)
        after=before
    else:
        if action=="accept":
            require(suggestion["status"]=="pending","需要逐条改选")
            links=visible["links"]
        elif action in ("add-related","remove-related"):
            topic=item["topic"]
            require(topic in tree and tree[topic]["level"] in (1,2),"请选择一级或二级关联目标。")
            links=list(before["links"])
            existing=next((link for link in links if link["topic"]==topic),None)
            if action=="add-related":
                require(not existing,"已有该归属。")
                links.append({"topic":topic,"role":"related","terms":[]})
            else:
                require(existing and existing["role"]=="related","所选目标不是现有关联。")
                links.remove(existing)
        else:
            require(bool(recheck)==(action=="replace-recheck"),"请在文献详情确认已有归属的替换。")
            links=item["links"]
        if action!="remove-related":
            require(links,"未指定目标")
        require(not before["automatic"],"请在文献详情明确处理历史自动归属。")
        after=assign(db,tree,base,pid,{"rev":row["rev"],"links":links})
    db.execute("UPDATE research_suggestions SET status=?,generation=generation+1 WHERE id=?",
               ({"accept":"accepted","reject":"rejected"}.get(action,"edited"),item["id"]))
    db.execute("INSERT INTO research_decisions VALUES(?,?,?,?,?,?,0)",
               (batch,pid,item["id"],dump([before,suggestion["status"]]),dump(after),action))


def apply_legacy_one(db, tree, base, batch, category, topic, pid, revision):
    require(fetch_one(db, """SELECT 1 FROM papers JOIN research_state ON paper=id
        WHERE id=? AND category_id=? AND mode='legacy' AND archived_at IS NULL""", (pid, category)),
        "旧分类或论文状态已变化")
    before = state(db, pid, tree)
    require(not before["links"])
    after = assign(db, tree, base, pid, {"rev": revision, "links": [{"topic": topic, "role": "core"}]})
    db.execute("""INSERT INTO research_decisions(batch,paper,before_json,after_json,action)
        VALUES(?,?,?,?,'legacy-map')""", (batch, pid, dump(before), dump(after)))


def map_legacy(db, tree, base, cmd):
    targets = cmd["papers"]
    require(1 <= len(targets) <= 500 and len({item["id"] for item in targets}) == len(targets))
    retry = cmd.get("token")
    require(retry is None or isinstance(retry, str) and 1 <= len(retry) <= 120)
    token = digest(["legacy-map", retry]) if retry else None
    payload = digest([base,cmd["category"],cmd["topic"],targets])
    if token:
        prior = fetch_one(db, "SELECT id,undone,request_digest FROM research_reviews WHERE token=?", (token,))
        if prior:
            require(not prior["undone"], "此批映射已撤销。")
            require(prior["request_digest"] == payload, "此令牌已用于其他映射清单。")
            return {"batch": prior["id"], "applied": len(targets)}
    batch = db.execute("INSERT INTO research_reviews(token,action,request_digest) VALUES(?,'legacy-map',?)",
                       (token,payload)).lastrowid
    for target in targets:
        apply_legacy_one(db,tree,base,batch,cmd["category"],cmd["topic"],target["id"],target["rev"])
    return {"batch": batch, "applied": len(targets)}


def restore_previous(db,tree,pid,before,after):
    require(before["automatic"]==after["automatic"],"历史自动归属需单独处理。")
    db.execute("DELETE FROM research_links WHERE paper=?",(pid,))
    for link in before["links"]:
        key=link["topic"]
        db.execute("INSERT INTO research_links VALUES(?,?,?,?,?)",
                   (pid,key,tree[key]["level"],link["role"],link["version"]))
        db.executemany("INSERT INTO research_terms(paper,topic,term) VALUES(?,?,?)",
                       [(pid,key,term) for term in link["terms"]])
    db.execute("DELETE FROM research_exclusions WHERE paper=?",(pid,))
    db.executemany("INSERT INTO research_exclusions VALUES(?,?)",[(pid,key) for key in before["excluded"]])
    db.execute("UPDATE research_state SET mode=?,rev=rev+1 WHERE paper=?", (before["mode"],pid))
    db.execute("UPDATE papers SET organization_version=organization_version+1 WHERE id=?", (pid,))
    restored=state(db,pid,tree)
    db.execute("INSERT INTO research_events(paper,rev,before_json,after_json) VALUES(?,?,?,?)",
               (pid,restored["rev"],dump(after),dump(restored)))
    return restored


def undo_one(db,tree,item):
    pid=item["paper"]
    after=json.loads(item["after_json"])
    require(state(db,pid,tree)==after,"有新的人工编辑")
    if item["action"] in ("legacy-map","manual-drop"):
        before = json.loads(item["before_json"])
        restore_previous(db,tree,pid,before,after)
        db.execute("UPDATE research_decisions SET reversed=1 WHERE batch=? AND paper=?", (item["batch"], pid))
        return
    before,prior=json.loads(item["before_json"])
    row=fetch_one(db, "SELECT * FROM research_suggestions WHERE id=?",(item["suggestion"],))
    require(row["version"]==version(db) and row["epoch"]==scalar(db,
        "SELECT epoch FROM research_state WHERE paper=?",(pid,)))
    require(not fetch_one(db, "SELECT 1 FROM research_suggestions WHERE paper=? AND id>?",(pid,row["id"])))
    db.execute("DELETE FROM research_refusals WHERE batch=? AND paper=?",(item["batch"],pid))
    db.execute("""INSERT INTO research_target_refusal_events(paper,target,action)
        SELECT paper,target,'reconsider' FROM research_target_refusals WHERE batch=? AND paper=?""",(item["batch"],pid))
    db.execute("DELETE FROM research_target_refusals WHERE batch=? AND paper=?",(item["batch"],pid))
    restored=restore_previous(db,tree,pid,before,after)
    db.execute("UPDATE research_suggestions SET status=?,rev=?,generation=generation+1 WHERE id=?",
               (prior,restored["rev"],row["id"]))
    db.execute("UPDATE research_decisions SET reversed=1 WHERE batch=? AND paper=?",(item["batch"],pid))


def latest_review(db):
    return scalar(db, """SELECT max(batch) FROM research_decisions WHERE reversed=0 AND batch IN
        (SELECT id FROM research_reviews WHERE undone=0 AND action<>'legacy-segmented')""")


def skip(item,error):
    return {"paper":item["paper"],"reason":error.error["message"] if isinstance(error,RequestError) else "未保存，请重查"}


def undo_batch(db,tree,batch):
    require(type(batch) is int and latest_review(db)==batch)
    targets=fetch_all(db, "SELECT * FROM research_decisions WHERE batch=? AND reversed=0",(batch,))
    applied,skipped=[],[]
    for item in targets:
        db.execute("SAVEPOINT review_item")
        try:
            undo_one(db,tree,item)
            applied.append(item["paper"])
        except (RequestError,sqlite3.Error,KeyError,ValueError,TypeError) as error:
            db.execute("ROLLBACK TO review_item")
            skipped.append(skip(item,error))
        finally:
            db.execute("RELEASE review_item")
    db.execute("UPDATE research_reviews SET undone=1 WHERE id=?",(batch,))
    return dict(batch=batch,applied=applied,skipped=skipped)


def review(root,cmd):
    base=cmd["version"]
    action=cmd["decision"]
    require(action in ("accept","edit","reject","undo","replace-recheck","add-related","remove-related","manual-drop"))
    with connect(root, transaction="immediate") as db:
        require(version(db)==base)
        tree=nodes(db)
        if action=="undo": return undo_batch(db,tree,cmd["batch"])
        targets=cmd["items"]
        require(0<len(targets)<=5000)
        require(action!="replace-recheck" or len(targets)==1)
        nonce=cmd["token"]
        require(isinstance(nonce,str) and 1<=len(nonce)<=120)
        token=digest(["research-review",nonce])
        payload=digest([base,action,targets])
        db.execute("INSERT OR IGNORE INTO research_reviews(token,action,request_digest) VALUES(?,?,?)",
                   (token,action,payload))
        batch=fetch_one(db, "SELECT id,request_digest FROM research_reviews WHERE token=? AND undone=0",(token,))
        require(batch and batch["request_digest"]==payload,"此令牌已用于其他审核清单。")
        batch=batch["id"]
    applied,skipped=[],[]
    for item in targets:
        try:
            with connect(root, transaction="immediate") as db:
                require(version(db)==base)
                require(fetch_one(db, "SELECT 1 FROM research_reviews WHERE id=? AND undone=0",(batch,)))
                apply_one(db,tree,base,batch,item,action)
            applied.append(item["paper"])
        except (RequestError,sqlite3.Error,KeyError,ValueError,TypeError) as error:
            skipped.append(skip(item,error))
    return dict(batch=batch,applied=applied,skipped=skipped)

def tick(root,gateway=None):
    groups={}
    with connect(root, transaction="immediate") as db:
        todo=fetch_all(db, f"""SELECT q.paper,q.auto_token,s.touched,s.rev,
            NOT EXISTS(SELECT 1 FROM research_suggestions WHERE paper=q.paper AND status IN ('pending','insufficient','conflict'))
            FROM research_queue q JOIN papers p ON q.paper=p.id
            JOIN research_state s ON q.paper=s.paper WHERE q.pending AND s.mode='open' AND p.version_state='ready'
            AND p.storage_state='ready' AND p.archived_at IS NULL
            AND NOT {VERIFYING} AND NOT {RETRIEVING}
            LIMIT 25""")
        if not todo: return
        tree = nodes(db)
        if tree:
            analyze(db, [pid for pid, *_, needed in todo if needed], tree, version(db))
        continuous = fetch_one(db, "SELECT token FROM research_grants WHERE continuous=1")
        updates = []
        for pid, token, touched, rev, _ in todo:
            eligible = token and not touched and not rev
            keep = eligible and continuous and token == continuous[0]
            if eligible and not keep:
                groups.setdefault(token, []).append(pid)
            updates.append((token if keep else None, pid))
        db.executemany("UPDATE research_queue SET pending=0,auto_token=? WHERE paper=?", updates)
    if gateway:
        for token,ids in groups.items():
            try:
                gateway.automatic(ids,token)
            except RequestError:
                continue


async def background(root,gateway):
    import asyncio,logging
    from .worker_lifecycle import local_operation
    while True:
        await asyncio.sleep(2)
        try:
            await local_operation(tick,root,gateway)
            await local_operation(gateway.auto.dispatch)
            run=execute_once(root, "SELECT id FROM research_runs WHERE kind='classify' AND status='queued' ORDER BY id LIMIT 1")
            if run:
                await gateway.step(run[0])
        except Exception:
            logging.getLogger("workbench").warning("event=research_local_failed")

