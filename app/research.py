"""Local-only research commands. The session capability belongs to one open library."""
import json
import uuid
from .db import connect, dump, fetch_one, scalar, column, fetch_dicts
from .errors import RequestError
from .organization import name_key


CONFLICT = "数据已变化，请刷新后重试。"


def require(condition, message=CONFLICT):
    if not condition: raise RequestError(409, "RESEARCH_CONFLICT", message)


def nodes(db):
    return {row["id"]: dict(row) | {"attrs": json.loads(row["attrs"])}
            for row in db.execute("SELECT * FROM research_nodes ORDER BY level,norm")}


def topic_counts(db, scope_query, parameters=()):
    """Expand the small topic hierarchy once, then deduplicate within each ancestor."""
    return dict(db.execute(f"""WITH RECURSIVE ancestors(topic,node,parent) AS MATERIALIZED (
        SELECT id,id,parent FROM research_nodes WHERE level<3
        UNION ALL SELECT a.topic,n.id,n.parent FROM ancestors a JOIN research_nodes n ON n.id=a.parent
    ) SELECT node,count(DISTINCT paper) FROM ancestors JOIN research_links USING(topic)
      WHERE paper IN ({scope_query}) GROUP BY node""", parameters))


def tree_order(db):
    return dict(db.execute("SELECT node,position FROM research_tree_order"))


def set_node_order(db,key,position,version):
    if position is None:
        db.execute("DELETE FROM research_tree_order WHERE node=?",(key,))
    else:
        db.execute("INSERT OR REPLACE INTO research_tree_order(node,position) VALUES(?,?)",(key,position))
    db.execute("INSERT INTO research_order_events(version,node,position) VALUES(?,?,?)",(version,key,position))


def reorder(db,tree,cmd):
    anchor=tree.get(cmd.get("anchor"))
    require(anchor,"主题已变化，请刷新。")
    order=tree_order(db)
    current=sorted((node for node in tree.values() if node["parent"]==anchor["parent"]),
                   key=lambda node:(order.get(node["id"],1<<62),node["norm"],node["id"]))
    ids=[node["id"] for node in current]
    requested=cmd.get("order")
    require(cmd.get("before")==ids and isinstance(requested,list) and len(requested)==len(ids)
            and set(requested)==set(ids),"同级顺序已变化，请重新选择。")
    for position,key in enumerate(requested):
        if position!=order.get(key):
            set_node_order(db,key,position,cmd["version"])
    return tree_order(db)


def path(tree, key):
    result = []
    while key:
        result.insert(0, tree[key])
        key = tree[key]["parent"]
    return result


def active_path(tree, key):
    return all(n["active"] for n in path(tree, key))


def path_names(tree, key):
    return [n["name"] for n in path(tree, key)]


def target_node(tree, key):
    require(key in tree and tree[key]["level"] in (1, 2) and active_path(tree, key), "请选择已启用的一级或二级主题。")


def state(db, paper, tree=None):
    row = fetch_one(db, "SELECT mode,rev,metadata,automatic FROM research_state WHERE paper=?", (paper,))
    require(row)
    links = []
    for link in db.execute("SELECT * FROM research_links WHERE paper=? ORDER BY role", (paper,)):
        if tree is None:
            tree = nodes(db)
        topic = link["topic"]
        terms = column(db, "SELECT term FROM research_terms WHERE paper=? AND topic=?", (paper,topic))
        branch = path(tree, topic)
        links.append(dict(link) | {"inactive":not all(n["active"] for n in branch), "path":[n["name"] for n in branch],
                                   "terms": terms, "labels": [tree[t]["name"] for t in terms]})
    facets = {}
    for kind,value in db.execute("SELECT kind,value FROM research_facets WHERE paper=?", (paper,)):
        facets.setdefault(kind, []).append(value)
    return dict(row) | {"metadata":json.loads(row["metadata"]), "links": links, "facets": facets, "excluded": column(db, "SELECT node FROM research_exclusions WHERE paper=?", (paper,))}


def assign(db, tree, version, paper, cmd):
    before = state(db, paper, tree)
    require(before["rev"] == cmd["rev"])
    require(fetch_one(db, "SELECT 1 FROM papers WHERE id=? AND storage_state='ready' AND version_state='ready'",
                       (paper,)))
    links = cmd["links"]
    mode = "manual" if links else "cleared"
    if cmd.get("facetsOnly"):
        require(links == before["links"] and not any(cmd.get(k) for k in ("release","exclude","restore")))
        mode = before["mode"]
    if cmd.get("release"):
        require(before["mode"] == "cleared" and not links)
        mode = "open"
    old = {l["topic"]: l["terms"] for l in before["links"]}
    selected = set()
    db.execute("DELETE FROM research_links WHERE paper=?", (paper,))
    for link in links:
        key = link["topic"]
        require(key in tree and tree[key]["level"] in (1,2), "请选择一级或二级主题。")
        require(key in old or active_path(tree, key), "该主题已停用。")
        selected.add(key)
        db.execute("INSERT INTO research_links VALUES(?,?,?,?,?)",
                   (paper,key,tree[key]["level"],link["role"],version))
        for term in link.get("terms", []):
            require(term in tree and tree[term]["parent"] == key and tree[term]["level"] == 3, "细分词所属主题不符。")
            require(term in old.get(key,[]) or active_path(tree, term), "细分词已停用。")
            selected.add(term)
            db.execute("INSERT INTO research_terms(paper,topic,term) VALUES(?,?,?)",(paper,key,term))
    removed = set(old).union(*old.values()) - selected
    excluded = set(before["excluded"]) | removed | set(cmd.get("exclude",[]))
    excluded -= set(cmd.get("restore",[]))
    require(not selected.intersection(excluded), "请先明确解除排除。")
    db.execute("DELETE FROM research_exclusions WHERE paper=?", (paper,))
    db.executemany("INSERT INTO research_exclusions VALUES(?,?)", [(paper,k) for k in excluded])
    if "facets" in cmd:
        db.execute("DELETE FROM research_facets WHERE paper=?", (paper,))
        for kind,values in cmd["facets"].items():
            db.executemany("INSERT INTO research_facets VALUES(?,?,?)",
                           [(paper,kind,value.strip()) for value in set(values) if value.strip()])
    db.execute("UPDATE research_state SET mode=?,rev=rev+1,touched=1,automatic=? WHERE paper=?", (mode,before["automatic"] if cmd.get("facetsOnly") else 0,paper))
    db.execute("UPDATE papers SET organization_version=organization_version+1 WHERE id=?", (paper,))
    after = state(db,paper,tree)
    db.execute("INSERT INTO research_events(paper,rev,before_json,after_json) VALUES(?,?,?,?)",
               (paper,after["rev"],dump(before),dump(after)))
    return after


def create_term(db,tree,base,cmd):
    from .organization import valid_name

    paper,topic=cmd["paper"],cmd["topic"]
    require(fetch_one(db, "SELECT 1 FROM papers WHERE id=? AND archived_at IS NULL",(paper,)),"归档论文不可增建细分词。")
    before=state(db,paper,tree)
    require(before["rev"]==cmd["rev"] and before["mode"]=="manual" and not before["automatic"],
            "论文归属已变化，请重新载入。")
    require(topic in tree and tree[topic]["level"]==2 and any(link["topic"]==topic for link in before["links"])
            and active_path(tree, topic),"请选择该论文有效的二级归属。")
    name=valid_name(cmd["name"])
    require(all(node["parent"]!=topic or node["norm"]!=name_key(name) for node in tree.values()),"已有同名细分词，请从现有词中选择。")
    publish(db,tree,{"rows":[{"path":path_names(tree, topic)+[name]}]})
    current=nodes(db)
    term=next(node["id"] for node in current.values() if node["parent"]==topic and node["norm"]==name_key(name))
    links=[{"topic":link["topic"],"role":link["role"],"terms":link["terms"]+([term] if link["topic"]==topic else [])}
           for link in before["links"]]
    return assign(db,current,base+1,paper,{"rev":before["rev"],"links":links})


def publish(db, tree, cmd, *, baseline=None):
    index = {(r["parent"],r["norm"]):k for k,r in tree.items()}
    for item in cmd.get("rows",[]):
        require(isinstance(item.get("attrs",{}),dict) and not item.get("error"),"请先解决行内冲突。")
        names = item["path"]
        require(1 <= len(names) <= 4, "层级超限")
        parent = None
        for level,name in enumerate(names):
            norm = name_key(name)
            require(norm and len(name)<=240, "名称为空或过长。")
            if not (key := index.get((parent,norm))):
                key = uuid.uuid4().hex
                final = level == len(names)-1
                db.execute("INSERT INTO research_nodes(id,level,parent,name,norm,active,attrs) VALUES(?,?,?,?,?,?,?)",
                           (key,level,parent,name,norm,item.get("active",1) if final else 1,
                            dump(item.get("attrs",{}) if final else {})))
                index[parent,norm] = key
            elif level == len(names)-1:
                prior = tree.get(key) or dict(fetch_one(db, "SELECT * FROM research_nodes WHERE id=?",(key,)))
                require(not item.get("attrs") or item["attrs"] == prior["attrs"] or dump(item["attrs"]) == prior["attrs"],
                        "已有同名节点，属性不同，请单独编辑。")
            parent = key
    for item in cmd.get("changes",[]):
        key = item["id"]
        require(key in tree and isinstance(item["attrs"],dict))
        require(not fetch_one(db, "SELECT 1 FROM research_redirects WHERE source=?", (key,)),
                "该节点已迁移，请维护新节点。")
        name = item["name"]
        require(name_key(name) and len(name)<=240)
        db.execute("UPDATE research_nodes SET name=?,norm=?,active=?,attrs=? WHERE id=?",
                   (name,name_key(name),item["active"],dump(item["attrs"]),key))
    current = nodes(db)
    if current != (tree if baseline is None else baseline):
        db.execute("INSERT INTO research_versions(snapshot) VALUES(?)", (dump(list(current.values())),))


def legacy_inheritance(db, tree, cmd):
    from .research_review import digest

    domain = tree.get(cmd["domain"])
    require(domain and domain["level"] == 0 and domain["active"], "请选择已启用的研究领域。")
    ids = cmd["categories"]
    require(isinstance(ids, list) and 1 <= len(ids) <= 500
            and all(type(key) is int for key in ids) and len(set(ids)) == len(ids))
    categories = fetch_dicts(db, "SELECT id,name,active FROM categories WHERE id IN (SELECT value FROM json_each(?)) ORDER BY id", (dump(ids),))
    require(len(categories) == len(ids), "部分旧主分类已改变。")
    siblings = {n["norm"]: n for n in tree.values() if n["parent"] == domain["id"]}
    for category in categories:
        existing = siblings.get(name_key(category["name"]))
        category["status"] = "新增" if not existing else "复用" if existing["active"] == category["active"] else "启停冲突"
    fingerprint = digest([cmd["version"], domain["id"], categories])
    if cmd["action"] == "inherit-preview":
        return {"rows": categories, "digest": fingerprint}
    require(cmd.get("digest") == fingerprint, "继承预览已过期。")
    require(all(row["status"] != "启停冲突" for row in categories), "请先处理同名节点的启停冲突。")
    publish(db, tree, {"rows": [{"path": [domain["name"], row["name"]], "active": row["active"]}
                                for row in categories if row["status"] == "新增"]})
    return True


def mount(app, root, prefix):
    import hashlib
    import sqlite3
    import time
    from threading import Lock
    from . import research_review as reviews
    from . import research_review_plan as plans
    from . import research_drop as drops
    from . import research_refusals as refusals
    from .research_scope import resolve,MAX_QUOTE
    from . import research_mapping as mapping
    from . import research_candidates as candidates
    session = uuid.uuid4().hex
    previews = {}
    preview_lock = Lock()
    app.state.research_session=session
    from .research_discovery import mount as mount_discovery
    mount_discovery(app,root,prefix,session)
    from .research_insights import mount as mount_insights
    mount_insights(app,root,prefix,session)

    from fastapi import UploadFile

    @app.post(prefix + "/research/preview")
    def preview(file: UploadFile, fmt: str, indent: int=2, tracked: bool=False):
        from .research_import import preview as parse
        scope = {}
        try:
            require(fmt in ("xlsx","csv","txt","md","json"))
            raw = file.file.read(3000001)
            rows = parse(raw, fmt, indent, scope)
        except Exception:
            raise RequestError(422,"IMPORT_INVALID","请核对文件格式、编码、列数和大小，Excel 仅支持无外链的单表 xlsx。") from None
        if not tracked: return rows
        from .research_exchange import omitted_rows, plans
        with connect(root, transaction="deferred") as db:
            base = reviews.version(db)
            tree = nodes(db)
            parsed = plans(db, tree, rows)
            missing = omitted_rows(db, tree, rows, scope) if fmt == "xlsx" else []
        token = uuid.uuid4().hex
        checksum = hashlib.sha256(raw).hexdigest()
        with preview_lock:
            if len(previews) >= 8:
                previews.pop(next(iter(previews)))
            previews[token] = (time.monotonic() + 600, base, checksum, rows)
        for row in parsed:
            row.pop("target",None)
            row.pop("destination",None)
            row.pop("merged",None)
            row.pop("baseline",None)
        return {"token": token, "digest": checksum, "version": base, "rows": parsed, "omitted":missing}

    @app.get(prefix + "/research")
    def read(include_counts: bool=True):
        with connect(root, transaction="deferred") as db:
            layout = fetch_one(db, "SELECT data FROM research_layout")
            tree = nodes(db)
            counts = topic_counts(db, """SELECT id FROM papers WHERE storage_state='ready'
                AND version_state='ready' AND archived_at IS NULL""") if include_counts else {}
            return dict(session=session,version=reviews.version(db),
                        nodes=list(tree.values()),counts=counts,layout=json.loads(layout[0]) if layout else {},order=tree_order(db))

    @app.post(prefix + "/research/filter")
    async def parse_filter(cmd:dict):
        from .agent_tasks import FilterIntent,FILTER_PROMPT
        require(cmd.get("session")==session)
        gateway=app.state.research_model
        if "token" not in cmd:
            text=cmd.get("instruction","")
            require(isinstance(text,str) and 1<len(text)<=300)
            if cmd.get("local") is True: return local_filter(root,text,partial=True)
            return gateway.task_quote(session,"filter",{"instruction":text},cmd.get("ceiling"))
        def validate(answer,fields):
            clauses=[label+"是"+value for label,value in [("标题",answer.title),("作者",answer.author)] if value]
            clauses.extend("标签是"+v for v in answer.tags)
            if answer.category:
                clauses.append("研究"+answer.category)
            text="、".join(clauses) if clauses and not answer.unsupported else fields["instruction"]
            return local_filter(root,text,partial=True)
        return await gateway.task_send(session,cmd["token"],"filter",FILTER_PROMPT,FilterIntent,validate)

    @app.get(prefix + "/research/suggestions")
    def suggestions():
        with connect(root, transaction="deferred") as db:
            last=reviews.latest_review(db)
            refused=[reviews.suggestion_view(r)|{"batch":r["batch"]}
                     for r in db.execute("""SELECT a.*,d.batch,p.title FROM research_decisions d
                         JOIN research_suggestions a ON a.id=d.suggestion JOIN papers p ON p.id=a.paper
                         JOIN research_state s ON s.paper=a.paper
                         WHERE d.action='reject' AND NOT d.reversed AND a.status='rejected'
                         AND a.version=? AND a.rev=s.rev AND a.epoch=s.epoch AND p.archived_at IS NULL
                         ORDER BY d.batch DESC""",(reviews.version(db),))]
            target_refusals=fetch_dicts(db, """SELECT r.paper,r.target,r.label,p.title
                FROM research_target_refusals r JOIN papers p ON p.id=r.paper ORDER BY r.paper,r.target""")
            return dict(items=reviews.pending(db),refused=refused,last=last,version=reviews.version(db),
                        target_refusals=target_refusals,plans=plans.recent(root,db))

    @app.get(prefix + "/research/export")
    def export(fmt:str="json"):
        from fastapi.responses import Response
        from .research_import import TEMPLATE_EXAMPLES, write_workbook
        require(fmt in {"json", "csv", "xlsx", "md", "txt", "blank", "example"}, "不支持的导出格式。")
        with connect(root) as db:
            if fmt == "json": return portable(db)
            if fmt == "csv": return portable_csv(db)
            if fmt in {"md", "txt"}: return portable_outline(db, fmt)
            rows = {"blank": (), "example": TEMPLATE_EXAMPLES}.get(fmt)
            scope = None
            if rows is None:
                from .research_exchange import namespace
                db.execute("BEGIN")
                rows = portable(db)["rows"]
                scope = (namespace(db),reviews.version(db))
            return Response(write_workbook(rows,scope=scope),
                media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                headers={"Content-Disposition": f'attachment; filename="research-{fmt}.xlsx"'})

    @app.get(prefix + "/research/legacy")
    def legacy():
        with connect(root) as db:
            return fetch_dicts(db, """SELECT p.id,p.title,p.category_id,p.category_source,
                 p.category_confirmed,c.name,c.active,s.rev FROM papers p JOIN categories c ON p.category_id=c.id
                 JOIN research_state s ON p.id=s.paper WHERE s.mode='legacy' AND p.storage_state='ready'
                 AND p.version_state='ready' AND p.archived_at IS NULL ORDER BY c.name,p.id""")

    @app.get(prefix + "/research/mapping-batches")
    def mapping_batches():
        with connect(root, transaction="deferred") as db:
            return mapping.history(db, root)

    @app.get(prefix + "/research/candidates")
    def candidates_view():
        with connect(root, transaction="deferred") as db:
            return {"version":reviews.version(db),"groups":candidates.candidate_groups(db)}

    @app.get(prefix + "/research/billing")
    def billing():
        return app.state.research_model.billing_view()

    @app.get(prefix + "/research/automatic")
    def automatic():
        return app.state.research_model.auto.status(session)

    tree_commands = {
        "reorder": reorder, "restructure": restructure,
        "candidate-create": candidates.decide, "candidate-ignore": candidates.decide,
        "inherit-preview": legacy_inheritance, "inherit": legacy_inheritance,
    }

    @app.post(prefix + "/research")
    def write(cmd: dict):
        require(cmd.get("session")==session,"文献库已切换，请刷新。")
        action = cmd.get("action")
        if action=="enable-automatic":
            return app.state.research_model.auto.enable(session,cmd.get("confirmation"))
        if action=="budget-set":
            return app.state.research_model.set_budget(cmd.get("currency"),cmd.get("monthly"),cmd.get("requests"))
        if action=="billing-reconcile":
            return app.state.research_model.reconcile(cmd.get("call"),cmd.get("amount"),cmd.get("proof"))
        if action in ("quote","scope-preview","review-freeze","review-submit","drop-preview"):
            try:
                if action=="review-submit":
                    require(set(cmd)<={"action","session","version","plan"},"提交只接受冻结清单编号。")
                    return plans.submit(root,cmd["plan"])
                if action=="review-freeze": return plans.freeze(root,cmd)
                if action=="drop-preview": return drops.freeze(root,cmd)
                scope=cmd.get("scope",{"kind":"selected","papers":cmd.get("papers",[])})
                ids=resolve(root,scope,MAX_QUOTE)
                if action=="scope-preview": return {"papers":ids,"count":len(ids)}
                return app.state.research_model.preview(session,ids,cmd["ceiling"],cmd.get("abstract",False),
                    group=cmd.get("group",1),standards=cmd.get("standards",False),propose=cmd.get("propose",False),
                    recheck=cmd.get("recheck",False) or scope.get("kind")=="recheck")
            except (KeyError,TypeError,ValueError,AttributeError) as error:
                raise RequestError(422,"INVALID_BATCH","请核对批次范围和审核字段。") from error
        if action=="grant": return app.state.research_model.grant(session,cmd["token"],cmd["days"])
        if action=="revoke-grant":
            app.state.research_model.revoke_grant()
            return True
        if action=="confirm": return app.state.research_model.confirm(session,cmd["token"])
        if action=="control": return app.state.research_model.control(cmd["run"],cmd["command"])
        if action=="review":
            require(cmd.get("decision")!="manual-drop","拖放写入仅接受已确认的冻结清单。")
            return reviews.review(root,cmd)
        try:
            action = cmd["action"]
            if action == "local":
                from .research_local import analyze_selection
                return analyze_selection(root, cmd)
            with connect(root, transaction="immediate") as db:
                version = reviews.version(db)
                if action=="layout":
                    db.execute("INSERT OR REPLACE INTO research_layout VALUES(1,?)",(dump(cmd["layout"]),))
                    return True
                require(version == cmd["version"])
                tree = nodes(db)
                if isinstance(action, str) and action in tree_commands:
                    return tree_commands[action](db, tree, cmd)
                if action in ("reject-target", "reconsider-target"):
                    return refusals.change(db,tree,version,cmd)
                if action=="reconsider":
                    decision=fetch_one(db, """SELECT * FROM research_decisions WHERE batch=? AND suggestion=?
                        AND paper=? AND action='reject' AND reversed=0""",(cmd["batch"],cmd["id"],cmd["paper"]))
                    require(decision)
                    require(scalar(db, "SELECT count(*) FROM research_target_refusals WHERE paper=? AND batch=?",
                                       (cmd["paper"],cmd["batch"]))<=1,
                            "该建议包含多项拒绝，请逐项选择重新考虑。")
                    reviews.source(db,cmd["paper"])
                    reviews.undo_one(db,tree,decision)
                    return True
                if action=="metadata":
                    values=cmd["fields"]
                    require(set(values)<= {"title","abstract","author_keywords"})
                    require(all(isinstance(v,str) and len(v)<=5000 for v in values.values()))
                    if "author_keywords" in values:
                        values["author_keywords"]=values["author_keywords"].split("、")
                    require(db.execute("UPDATE research_state SET metadata=?,rev=rev+1 WHERE paper=? AND rev=?",
                                       (dump(values),cmd["paper"],cmd["rev"])).rowcount)
                    return True
                if action=="map": return reviews.map_legacy(db, tree, version, cmd)
                if action in ("map-start", "map-step", "map-retry", "map-undo"):
                    update = mapping.start if action == "map-start" else mapping.advance
                    return update(db, root, tree, version, cmd)
                if action=="impact":
                    if "operation" in cmd: return restructure_preview(db,tree,cmd)
                    return impact(db,tree,cmd["id"])
                if action=="assign": return assign(db,tree,version,cmd["paper"],cmd)
                if action=="term-create": return create_term(db,tree,version,cmd)
                if action=="publish-import":
                    from .research_exchange import apply_exchange
                    with preview_lock:
                        frozen = previews.get(cmd["token"])
                    require(frozen and frozen[0] >= time.monotonic()
                            and frozen[1] == version and frozen[2] == cmd["digest"], "文件预览已过期。")
                    selected = cmd["lines"]
                    require(isinstance(selected,list) and 0 < len(selected) <= len(frozen[3])
                            and all(type(line) is int for line in selected))
                    require(len(set(selected)) == len(selected), "选择项重复。")
                    apply_exchange(db, tree, frozen[3], set(selected))
                    return True
                require(action=="publish")
                publish(db,tree,cmd)
                return True
        except (sqlite3.IntegrityError,KeyError,ValueError,TypeError,AttributeError) as error:
            raise RequestError(422,"INVALID_RESEARCH","请核对同名冲突、核心唯一性、属性及父级。") from error

def filter_sql(raw, filters, args):
    try:
        f = json.loads(raw)
        require(set(f) <= {"topics","terms","all","facets","from","to","mode","core","unknown","auto","ids"})
        if f.get("unknown"):
            filters.append("p.year IS NULL")
        if "auto" in f:
            filters.append("p.id IN (SELECT paper FROM research_state WHERE automatic=?)")
            args.append(int(f["auto"]))
        if "ids" in f:
            filters.append("p.id IN (SELECT value FROM json_each(?))")
            args.append(dump(f["ids"]))
        role = " AND role='core'" if f.get("core") else ""
        topic = """p.id IN (WITH RECURSIVE branch(id) AS (
            SELECT id FROM research_nodes WHERE id=? AND level<3 UNION ALL
            SELECT n.id FROM research_nodes n JOIN branch b ON n.parent=b.id WHERE n.level<3)
            SELECT paper FROM research_links WHERE topic IN branch""" + role + ")"
        term = "p.id IN (SELECT paper FROM research_terms WHERE term=?)"
        joiner = " AND " if f.get("all") else " OR "
        for field, predicate in (("topics", topic), ("terms", term)):
            keys = list(f.get(field, []))
            if keys:
                filters.append("(" + joiner.join([predicate] * len(keys)) + ")")
                args.extend(keys)
        for kind, values in f.get("facets",{}).items():
            filters.append("p.id IN (SELECT paper FROM research_facets WHERE kind=? AND value IN (SELECT value FROM json_each(?)))")
            args.extend([kind,dump(values)])
        for key,sign in (("from",">="),("to","<=")):
            if f.get(key):
                filters.append("p.year"+sign+"?")
                args.append(int(f[key]))
        if mode := f.get("mode"):
            special = {
                "pending": "p.id IN (SELECT paper FROM research_suggestions WHERE status IN ('pending','insufficient','conflict'))",
                "rejected": "p.id IN (SELECT paper FROM research_target_refusals UNION SELECT paper FROM research_refusals)",
                "recent": "date(p.created_at,'localtime')>=date('now','localtime','-29 days')",
            }
            filters.append(special.get(mode, "p.id IN (SELECT paper FROM research_state WHERE mode=?)"))
            if mode not in special:
                args.append(mode)
    except (TypeError,ValueError,AttributeError):
        raise RequestError(422,"INVALID_FILTER","请核对筛选条件。") from None

def impact(db,tree,key):
    branch = [k for k in tree if any(p["id"] == key for p in path(tree, k))]
    ids = dump(branch)
    rows=db.execute("""SELECT DISTINCT p.id,p.title,s.rev FROM papers p JOIN research_state s ON p.id=s.paper
        WHERE p.id IN (
          SELECT paper FROM research_links WHERE topic IN (SELECT value FROM json_each(?))
          UNION SELECT paper FROM research_terms WHERE term IN (SELECT value FROM json_each(?))
          UNION SELECT paper FROM research_exclusions WHERE node IN (SELECT value FROM json_each(?)))
        ORDER BY p.id""",(ids,ids,ids))
    return {"nodes": branch, "papers": list(map(dict, rows))}


def restructure_preview(db,tree,cmd):
    key=cmd["id"]
    source=tree[key]
    changes=impact(db,tree,key)
    action=cmd["operation"]
    require(action in ("move","merge","retire"))
    require(source["active"],"目标已停用。")
    conflicts=[]
    target_id=cmd.get("target")
    if action!="retire":
        target=tree.get(target_id)
        require(target and target_id not in changes["nodes"] and active_path(tree, target_id),
                "请选择有效目标。")
        require(target["level"]==source["level"]-(action=="move"),"目标层级不符。")
        require(action!="move" or target_id!=source["parent"],"目标与当前父级相同。")
        incoming=[source] if action=="move" else [n for n in tree.values() if n["parent"]==key]
        taken={n["norm"] for n in tree.values() if n["parent"]==target_id}
        conflicts=[n["name"] for n in incoming if n["norm"] in taken]
    return changes | {"operation":action, "target":target_id,"conflicts":conflicts}


def restructure(db,tree,cmd):
    key=cmd["id"]
    previous=cmd["impact"]
    preview=restructure_preview(db,tree,cmd)
    changes={"nodes":preview["nodes"],"papers":preview["papers"]}
    require(previous==(preview if "operation" in previous else changes),"受影响的范围已改变，请重新预览。")
    require(not preview["conflicts"],"目标下存在同名项「"+"、".join(preview["conflicts"])+"」，请先人工消歧。")
    action=preview["operation"]
    if action!="retire":
        parent=preview["target"]
        # Material changes use fresh IDs. Existing assignments/exclusions stay on the historical path.
        replacements={}
        for old in changes["nodes"]:
            n=tree[old]
            if old==key and action=="merge":
                replacements[old]=parent
                continue
            destination=parent if old==key else replacements[n["parent"]]
            collision=fetch_one(db, "SELECT 1 FROM research_nodes WHERE parent=? AND norm=?",(destination,n["norm"]))
            require(not collision,"目标下存在同名项「"+n["name"]+"」，请先人工消歧。")
            new=uuid.uuid4().hex
            db.execute("INSERT INTO research_nodes(id,level,parent,name,norm,active,attrs) VALUES(?,?,?,?,?,?,?)",
                       (new,n["level"],destination,n["name"],n["norm"],n["active"],dump(n["attrs"])))
            replacements[old]=new
        for old,new in replacements.items():
            db.execute("INSERT INTO research_redirects VALUES(?,?,(SELECT max(id)+1 FROM research_versions))",(old,new))
    db.execute("UPDATE research_nodes SET active=0 WHERE id=?",(key,))
    db.execute("INSERT INTO research_versions(snapshot) VALUES(?)",(dump(list(nodes(db).values())),))
    return changes


def summaries(db,rows):
    """One page, one query. Never send term lists with each library row."""
    if not rows: return {}
    result={}
    for r in db.execute("""SELECT s.paper,s.mode,s.rev,l.role,l.topic,t.name,parent.name AS parent_name,
        domain.name AS domain_name, EXISTS(
        SELECT 1 FROM research_suggestions a WHERE a.paper=s.paper AND a.status IN ('pending','conflict','insufficient')
        ) AS pending FROM research_state s
        LEFT JOIN research_links l ON s.paper=l.paper LEFT JOIN research_nodes t ON l.topic=t.id
        LEFT JOIN research_nodes parent ON parent.id=t.parent LEFT JOIN research_nodes domain ON domain.id=parent.parent
        WHERE s.paper IN (SELECT value FROM json_each(?)) ORDER BY s.paper,l.role""",
        (dump([row["id"] for row in rows]),)):
        data=result.setdefault(r["paper"],dict(mode=r["mode"],rev=r["rev"],pending=r["pending"],links=[]))
        if r["topic"]:
            path_names=[r[field] for field in ("domain_name","parent_name","name") if r[field] is not None]
            data["links"].append(dict(topic=r["topic"],role=r["role"],path=path_names))
    return result

def local_filter(root, instruction, *, partial=False):
    import datetime
    import re
    result=dict(title="",author="",category_id=None,tag_ids=[],research={},summary=[])
    if partial:
        result["unresolved"]=[]
    f=result["research"]
    text=instruction.strip()
    year=datetime.date.today().year
    if (span := re.match(r"近(十|五|三|[0-9]{1,2})年",text)):
        count={"十":10,"五":5,"三":3}.get(span[1]) or int(span[1])
        require(count>0,"请选择有效年限。")
        f.update({"from":year-count+1,"to":year})
        result["summary"].append(f"{year-count+1} 至 {year} 年")
        text=text[span.end():]
    method=re.match("使用(.+?)方法",text)
    facets={}
    if method:
        facets["method"]=[method[1]]
        result["summary"].append("方法 · "+method[1])
        text=text[method.end():]
    if (kind := re.search("的(理论论文|实证论文|综述论文)$",text)):
        facets["paper_type"]=[kind[1]]
        result["summary"].append("类型 · "+kind[1])
        text=text[:kind.start()]
    with connect(root) as db:
        tree = None
        for clause in (part.strip() for part in re.split("[，、,；]",text)):
            if not clause: continue
            try:
                if (pair := re.fullmatch("(作者|题名|标题|标签|研究对象|理论基础)(?:是|为|包含|：|:)(.+)",clause)):
                    k,v=pair.groups()
                    v=v.strip()
                    if k=="标签":
                        tag=fetch_one(db, "SELECT id FROM tags WHERE normalized_name=?",(name_key(v),))
                        require(tag,"找不到标签「"+v+"」，请修改。")
                        result["tag_ids"].append(tag[0])
                    elif k in ("研究对象","理论基础"):
                        facets.setdefault("object" if k=="研究对象" else "theory",[]).append(v)
                    else:
                        field="author" if k=="作者" else "title"
                        require(not result[field],"同一字段请只填写一次。")
                        result[field]=v
                    result["summary"].append(k+" · "+v)
                else:
                    name=clause.removeprefix("研究")
                    if tree is None:
                        tree = nodes(db)
                    normalized = name_key(name)
                    choices=[n for n in tree.values() if n["level"]<3 and normalized in
                             (n["norm"], name_key(" / ".join(path_names(tree, n["id"]))))]
                    require(choices,"未识别「"+clause+"」，可改为“标题包含…”或“研究对象是…”。")
                    require(len(choices)==1,"同名主题，请指定完整路径（用 / 分隔）："+"；".join(
                        " / ".join(path_names(tree, n["id"])) for n in choices))
                    f.setdefault("topics",[]).append(choices[0]["id"])
                    result["summary"].append("主题 · "+name)
            except RequestError as error:
                if not partial: raise
                result["unresolved"].append({"text":clause,"message":error.error["message"]})
    require(result["summary"] or result.get("unresolved"),"请填写筛选条件。")
    f["facets"]=facets
    return result

def portable(db):
    from .research_exchange import exchange_rows
    from .research_review import version
    tree=nodes(db)
    return {"schema":1,"rows":list(exchange_rows(db,tree,version(db)))}


def portable_csv(db):
    import csv,io
    from .export_content import csv_cell
    from .research_import import table_rows
    stream=io.StringIO(newline="")
    writer=csv.writer(stream)
    for cells in table_rows(portable(db)["rows"]):
        writer.writerow(list(map(csv_cell,cells)))
    return stream.getvalue()


def portable_outline(db, fmt):
    rows = sorted(portable(db)["rows"], key=lambda row: tuple(map(name_key, row["path"])))
    lines = []
    for row in rows:
        level = len(row["path"]) - 1
        name = row["path"][-1]
        require(name == name.strip() and len(name.splitlines()) == 1,
                "大纲不能保留带首尾空白或换行的名称，请选择 JSON 或 Excel。")
        prefix = "#" * (level + 1) + " " if fmt == "md" else "  " * level
        lines.append(prefix + name)
    return "\n".join(lines) + ("\n" if lines else "")
