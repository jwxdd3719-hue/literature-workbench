"""Library-only examples, distribution, reminder and selective historical recovery."""
import json
import re
from collections import defaultdict
from itertools import combinations
from .db import connect,dump, fetch_one, scalar, fetch_dicts
from . import research_calendar
from .organization import name_key
from .research import active_path, nodes,require,path,impact,publish,set_node_order,tree_order
from .research_review import digest,version

ACTIVE="p.storage_state='ready' AND p.version_state='ready' AND p.archived_at IS NULL"
CASE_SOURCE="(json_extract(result,'$.case_source')=? OR json_extract(result,'$.reason') LIKE '人工案例 #'||?||' · %')"


def example(db,cmd):
    pid=cmd["paper"]
    op=cmd["op"]
    require(op in ("add","disable","enable","delete"))
    if op=="add":
        current=fetch_one(db, """SELECT s.* FROM research_state s JOIN papers p ON p.id=s.paper
            WHERE paper=? AND mode='manual' AND rev=? AND automatic=0 AND """+ACTIVE,(pid,cmd["rev"]))
        require(current,"只可主动选择已核实的人工归属。")
        require(fetch_one(db, "SELECT 1 FROM research_links WHERE paper=? AND role='core' AND version=?",(pid,version(db))),
                "请选择当前体系下具有已核实核心归属的论文。")
        db.execute("INSERT OR REPLACE INTO research_examples(paper,rev,version) VALUES(?,?,?)",(pid,current["rev"],version(db)))
    elif op=="delete":
        require(db.execute("DELETE FROM research_examples WHERE paper=? AND rev=?",(pid,cmd["rev"])).rowcount)
        db.execute("""DELETE FROM research_suggestions WHERE origin='case'
            AND status IN ('pending','conflict','insufficient','superseded','stale')
            AND NOT EXISTS(SELECT 1 FROM research_decisions d WHERE d.suggestion=research_suggestions.id) AND """+CASE_SOURCE,(pid,pid))
    else:
        if op=="enable":
            require(fetch_one(db, """SELECT 1 FROM research_examples e JOIN research_state s ON e.paper=s.paper
                JOIN papers p ON p.id=e.paper WHERE e.paper=? AND e.rev=? AND s.rev=e.rev AND s.automatic=0
                AND s.mode='manual' AND e.version=? AND EXISTS(SELECT 1 FROM research_links l
                    WHERE l.paper=e.paper AND l.role='core' AND l.version=e.version) AND """+ACTIVE,(pid,cmd["rev"],version(db))),
                "该案例已过期，请在论文详情重新核实。")
        require(db.execute("UPDATE research_examples SET enabled=? WHERE paper=? AND rev=?",
                           (op=="enable",pid,cmd["rev"])).rowcount)
    db.execute("UPDATE research_preferences SET case_epoch=case_epoch+1")
    update="""UPDATE research_suggestions SET status='stale',generation=generation+1
                 WHERE origin='case' AND status IN ('pending','insufficient','conflict')"""
    if op in ("add","enable"):
        db.execute(update)
    elif op=="disable":
        db.execute(update+" AND "+CASE_SOURCE,(pid,pid))
    return True


def terms(title,keywords):
    return {name_key(k) for k in json.loads(keywords) if k.strip()} | set(re.findall(r"[a-z]{4,}|[一-龥]{2,}",name_key(title or "")))


def similar(db,paper,choices):
    current=terms(paper["title"],paper["author_keywords_json"])
    scores=[]
    for r in db.execute("""SELECT p.id,p.title,p.author_keywords_json,l.topic,e.created FROM research_examples e
        JOIN papers p ON p.id=e.paper JOIN research_state s ON e.paper=s.paper
        JOIN research_links l ON e.paper=l.paper AND l.role='core'
        WHERE e.enabled AND e.rev=s.rev AND e.version=? AND s.automatic=0 AND s.mode='manual'
        AND l.version=e.version AND p.id<>? AND p.sha256<>?
        AND (? IS NULL OR coalesce(p.verified_doi,p.doi_key) IS NOT ?) AND """+ACTIVE,
        (version(db),paper["id"],paper["sha256"],paper["verified_doi"] or paper["doi_key"],paper["verified_doi"] or paper["doi_key"])):
        if r["topic"] not in choices: continue
        other=terms(r["title"],r["author_keywords_json"])
        same=current&other
        if same:
            scores.append((len(same)/len(current|other),r["topic"],r["id"],sorted(same)[:4],r["created"]))
    if not scores: return
    scores.sort(reverse=True)
    best=scores[0]
    if any(s[0]==best[0] and s[1]!=best[1] for s in scores):
        return
    return dict(links=[dict(topic=best[1],role="core",terms=[])],match=None,case_source=best[2],
                reason=f"人工案例 #{best[2]} · {best[4]} · 共同词 "+ "、".join(best[3]))


def overview(db):
    tree=nodes(db)
    totals=defaultdict(int)
    cells=defaultdict(int)
    cross=defaultdict(int)
    grouped=defaultdict(set)
    for link in db.execute("SELECT paper,topic FROM research_links"):
        grouped[link[0]].add(link[1])
    for r in db.execute("""SELECT p.id,p.year,s.mode,s.automatic FROM papers p JOIN research_state s ON s.paper=p.id WHERE """+ACTIVE):
        pid=r["id"]
        status="auto" if r["automatic"] else "confirmed" if grouped[pid] else "history" if r["mode"]=="legacy" else "none"
        totals[status]+=1
        topics=set()
        for key in grouped[pid]:
            for n in path(tree,key):
                topics.add(n["id"])
        for key in topics:
            cells[key,r["year"],status]+=1
        for a,b in combinations(sorted(topics),2):
            if tree[a]["level"] and tree[b]["level"] and tree[a]["parent"]!=b and tree[b]["parent"]!=a:
                cross[a,b]+=1
    pending=scalar(db, """SELECT count(DISTINCT a.paper) FROM research_suggestions a JOIN papers p ON a.paper=p.id
                        WHERE a.status IN ('pending','conflict','insufficient') AND """+ACTIVE)
    cleared=scalar(db, """SELECT count(*) FROM research_state s JOIN papers p ON p.id=s.paper
        WHERE s.mode='cleared' AND """+ACTIVE)
    rejected=scalar(db, """SELECT count(*) FROM papers p WHERE p.id IN
        (SELECT paper FROM research_target_refusals UNION SELECT paper FROM research_refusals) AND """+ACTIVE)
    recent=scalar(db, """SELECT count(*) FROM papers p WHERE date(p.created_at,'localtime')>=date('now','localtime','-29 days')
        AND """+ACTIVE)
    return dict(totals=totals,pending=pending,cells=[dict(topic=t,year=y,status=s,count=c) for (t,y,s),c in cells.items()],
                cross=[dict(topics=keys,count=n) for keys,n in cross.items()],cleared=cleared,rejected=rejected,recent=recent)


def potential(db):
    groups=defaultdict(set)
    ignored={r[0] for r in db.execute("SELECT signature FROM research_ignored")}
    for row in db.execute("""SELECT p.id,p.author_keywords_json FROM papers p JOIN research_state s ON p.id=s.paper
        WHERE s.mode IN ('open','historic') AND s.touched=0 AND NOT EXISTS(
          SELECT 1 FROM research_exclusions ex WHERE ex.paper=p.id) AND """+ACTIVE):
        for word in json.loads(row[1]):
            if word.strip():
                groups[name_key(word)].add(row[0])
    results=[]
    for word,ids in groups.items():
        key=digest([word,sorted(ids)])
        if key not in ignored and len(ids)>1:
            results.append(dict(word=word,papers=sorted(ids),signature=key))
    return sorted(results,key=lambda x:-len(x["papers"]))[:100]


def differences(db,tree,target):
    from .research_exchange import move_conflict

    row=fetch_one(db, "SELECT snapshot FROM research_versions WHERE id=?",(target,))
    require(row and target<version(db))
    old={n["id"]:n for n in json.loads(row[0])}
    fields=("name","active","attrs","parent")
    current_order=tree_order(db)
    previous_order={row["node"]:row["position"] for row in db.execute("""SELECT node,position,max(id)
        FROM research_order_events WHERE version<=? GROUP BY node""",(target,))}
    history=[{node["id"]:node for node in json.loads(snapshot)} for (snapshot,) in db.execute(
        "SELECT snapshot FROM research_versions WHERE id>? AND id<? ORDER BY id", (target,version(db)))]
    diff=[]
    for k,n in tree.items():
        if k not in old:
            diff.append(dict(id=k,created=True,now=n["name"]))
            continue
        if not any(n[f]!=old[k][f] for f in fields) and previous_order.get(k)==current_order.get(k):
            continue
        candidates=[snapshot[k] for snapshot in history if k in snapshot]
        prior=next((i for i in candidates if any(i[f]!=old[k][f] for f in fields)),n)
        properties=[]
        for field in ("name", "active", "parent"):
            if n[field] != old[k][field]:
                first=next((item[field] for item in candidates if item[field] != old[k][field]),n[field])
                change=dict(field=field,old=old[k][field],base=first,now=n[field])
                if field=="active" and old[k]["active"] and fetch_one(db,
                    "SELECT 1 FROM research_redirects WHERE source=?", (k,)):
                    change["error"]="该历史路径已重定向，不能直接重新启用。"
                if field=="parent":
                    parent=old[k]["parent"]
                    if not parent or parent not in tree or tree[parent]["level"]!=n["level"]-1 or not active_path(tree, parent):
                        change["error"]="历史父级已不可用。"
                    elif any(child["id"]!=k and child["parent"]==parent and child["norm"]==n["norm"] for child in tree.values()):
                        change["error"]="历史父级已有同名节点。"
                    elif move_conflict(db,tree,k,parent):
                        change["error"]="节点有正式引用、历史建议或重定向，需另行审阅。"
                properties.append(change)
        if previous_order.get(k)!=current_order.get(k):
            first_order=fetch_one(db, "SELECT position FROM research_order_events WHERE node=? AND version>? ORDER BY id LIMIT 1",
                                   (k,target))
            properties.append(dict(field="position",old=previous_order.get(k),base=first_order[0] if first_order else current_order.get(k),
                                   now=current_order.get(k)))
        for attr in sorted(old[k]["attrs"].keys() | n["attrs"].keys()):
            def value(node):
                return [node["attrs"][attr]] if attr in node["attrs"] else []
            original,current=value(old[k]),value(n)
            if original != current:
                first=next((value(item) for item in candidates if value(item) != original),current)
                properties.append(dict(field="attrs."+attr,old=original,base=first,now=current))
        diff.append(dict(id=k,created=False,old={f:old[k][f] for f in fields},base={f:prior[f] for f in fields},
                         now={f:n[f] for f in fields},fields=properties,impact=impact(db,tree,k)))
    return diff


def restore(db,tree,cmd):
    diff=differences(db,tree,cmd["target"])
    require(digest(diff)==cmd["digest"],"版本或受影响论文发生变化，请重新预览。")
    selectable={item["id"]:item for item in diff if not item["created"]}
    selected={}
    for entry in cmd["selected"]:
        key=entry if isinstance(entry,str) else entry["id"]
        require(key in selectable and key not in selected)
        options={item["field"] for item in selectable[key]["fields"] if not item.get("error")}
        chosen=options if isinstance(entry,str) else set(entry["fields"])
        require(chosen and chosen<=options)
        selected[key]=chosen
    require(selected)
    changes=[]
    moves=[]
    ordering=[]
    for key,chosen in selected.items():
        entry=selectable[key]
        change=dict(id=key, name=tree[key]["name"],active=tree[key]["active"],attrs=dict(tree[key]["attrs"]))
        for item in entry["fields"]:
            field=item["field"]
            if field not in chosen: continue
            if field=="parent":
                moves.append((item["old"],key))
                change["parent"]=item["old"]
            elif field=="position":
                ordering.append((key,item["old"]))
            elif field.startswith("attrs."):
                attr=field[6:]
                if item["old"]:
                    change["attrs"][attr]=item["old"][0]
                else:
                    change["attrs"].pop(attr,None)
            else:
                change[field]=item["old"]
        if chosen-{"position"}:
            changes.append(change)
    db.executemany("UPDATE research_nodes SET parent=? WHERE id=?",moves)
    if changes:
        publish(db,tree,{"changes":changes})
        db.execute("INSERT INTO research_restores VALUES(?,?,?)",(version(db),cmd["target"],dump(changes)))
    for key,position in ordering:
        set_node_order(db,key,position,version(db))
    return version(db)


def mount(app,root,prefix,session):
    @app.get(prefix+"/research/insights")
    def insights():
        with connect(root, transaction="deferred") as db:
            base=version(db)
            cases=fetch_dicts(db, """SELECT e.*,p.title,s.rev AS current_rev,
                 (e.rev=s.rev AND e.version=? AND s.mode='manual' AND s.automatic=0
                  AND EXISTS(SELECT 1 FROM research_links l WHERE l.paper=e.paper AND l.role='core' AND l.version=e.version)
                  AND """+ACTIVE+""") AS eligible FROM research_examples e
                 JOIN papers p ON p.id=e.paper JOIN research_state s ON s.paper=e.paper ORDER BY e.paper""",(base,))
            versions=fetch_dicts(db, "SELECT id,created FROM research_versions ORDER BY id DESC")
            reminder=dict(fetch_one(db, "SELECT *,due<=date('now','localtime') AS overdue FROM research_preferences"))
            return dict(version=base,cases=cases,versions=versions,reminder=reminder,
                        overview=overview(db),potential=potential(db))

    @app.post(prefix+"/research/insights")
    def change(cmd:dict):
        require(cmd.get("session")==session)
        with connect(root, transaction="immediate") as db:
            require(cmd["version"]==version(db))
            if cmd["action"]=="case": return example(db,cmd)
            if cmd["action"]=="ignore":
                db.execute("INSERT OR IGNORE INTO research_ignored VALUES(?)",(cmd["signature"],))
                return True
            if cmd["action"]=="reminder":
                if "months" in cmd:
                    return research_calendar.configure(db,cmd["months"])
                return research_calendar.respond(db,cmd.get("operation"),cmd.get("due"))
            tree=nodes(db)
            if cmd["action"]=="diff":
                diff=differences(db,tree,cmd["target"])
                return {"rows":diff,"digest":digest(diff)}
            if cmd["action"]=="restore": return restore(db,tree,cmd)
            require(False)
