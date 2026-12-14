"""Resolve portable identifiers without exposing internal node or paper identifiers."""
import hashlib
import json
import re
from collections import Counter

from .db import dump, fetch_one, scalar
from .organization import name_key
from .research import active_path, path_names, impact, nodes, publish, require

RULE_FIELDS = {"英文名", "定义", "研究边界", "包含词", "排除词", "别名", "判断规则", "外部编号"}
IDENTIFIER = re.compile(r"[a-f0-9]{32}")
CLEAR = "【清空】"


def opaque(value):
    return hashlib.sha256(value.encode()).hexdigest()[:32]


def namespace(db):
    uuid = scalar(db, "SELECT uuid FROM research_identity")
    return opaque("scheme-exchange:" + uuid)


def portable_attrs(node):
    return {key:value for key,value in node["attrs"].items()
            if key in RULE_FIELDS and (node["level"] or key == "外部编号")}


def exchange_rows(db, tree, version):
    source = namespace(db)
    numbers = {key:opaque(source+key) for key in tree}
    for key, node in tree.items():
        yield {"path": path_names(tree, key), "active":node["active"],
               "attrs":portable_attrs(node), "exchange":{"source":source,"base":version,
                   "id":numbers[key],"parent":numbers.get(node["parent"],"")}}


def descriptor(node):
    return {"name":node["name"],"active":node["active"],"attrs":portable_attrs(node)}


def parse_id(row):
    wire = row.get("exchange")
    if not isinstance(wire, dict): return None
    source, key, parent = (wire.get(field,"") for field in ("source","id","parent"))
    raw_base = wire.get("base")
    if (not all(isinstance(x,str) and IDENTIFIER.fullmatch(x) for x in (source,key))
            or type(raw_base) not in (int,str) or not str(raw_base).isascii()
            or not re.fullmatch(r"[0-9]{1,10}",str(raw_base))
            or not isinstance(parent,str) or (parent and not IDENTIFIER.fullmatch(parent))):
        return None
    return source, key, parent, int(raw_base)


def merge_values(base, current, incoming):
    merged = {"name":current["name"],"active":current["active"],"attrs":dict(current["attrs"])}
    conflicts = []
    for field in ("name","active",*incoming["attrs"]):
        is_property = field in ("name","active")
        previous,local,external = [(row if is_property else row["attrs"]).get(field)
                                    for row in (base,current,incoming)]
        if external == CLEAR and not is_property:
            external = None
        if external == previous or external == local:
            continue
        if local != previous:
            conflicts.append(field)
            continue
        values = merged if is_property else merged["attrs"]
        if external is None:
            values.pop(field,None)
        else:
            values[field] = external
    return merged, conflicts


def move_conflict(db, tree, node, parent):
    changes = impact(db,tree,node)
    keys = dump(changes["nodes"])
    refs = dict(db.execute("""WITH branch(node) AS (SELECT value FROM json_each(?))
        SELECT 'links',count(*) FROM research_links WHERE topic IN branch
        UNION ALL SELECT 'terms',count(*) FROM research_terms WHERE term IN branch
        UNION ALL SELECT 'exclusions',count(*) FROM research_exclusions WHERE node IN branch
        UNION ALL SELECT 'cases',count(*) FROM research_examples WHERE paper IN (
            SELECT paper FROM research_links WHERE topic IN branch
            UNION SELECT paper FROM research_exclusions WHERE node IN branch)
        UNION ALL SELECT 'redirects',count(*) FROM research_redirects WHERE source IN branch OR target IN branch
        UNION ALL SELECT 'events',count(*) FROM research_events WHERE EXISTS (
            SELECT 1 FROM branch WHERE instr(before_json,json_quote(node)) OR instr(after_json,json_quote(node)))
        UNION ALL SELECT 'suggestions',count(*) FROM research_suggestions WHERE EXISTS (
            SELECT 1 FROM branch WHERE instr(result,json_quote(node)))""", (keys,)))
    if not any(refs.values()) and active_path(tree, parent):
        return None
    return {"node":node, "from":path_names(tree, node),
            "to":path_names(tree, parent)+[tree[node]["name"]],
            "subtree":len(changes["nodes"]), "papers":len(changes["papers"]), "references":refs,
            "rule_nodes":sum(bool(tree[key]["attrs"]) for key in changes["nodes"])}


def omitted_rows(db, tree, rows, scope):
    """Compare with a known baseline. Missing rows are evidence for the preview only."""
    owner = namespace(db)
    scopes = {(meta[0],meta[3]) for row in rows if (meta:=parse_id(row))}
    if scope:
        scopes.add((scope["source"],scope["base"]))
    supplied = {(meta[0],meta[1]) for row in rows if (meta:=parse_id(row))}
    omitted = {}
    for source, base in sorted(scopes):
        if source == owner:
            record = fetch_one(db, "SELECT snapshot FROM research_versions WHERE id=?", (base,))
            snapshot = {node["id"]:node for node in json.loads(record[0])} if record else {}
            for key in snapshot:
                number = opaque(source+key)
                if (source,number) not in supplied:
                    omitted[source,number] = {"id":number,"path":path_names(snapshot, key),"base":base}
        else:
            for link in db.execute("""SELECT exchange_id,node FROM research_exchange_nodes
                    WHERE source=? AND source_version<=?""", (source,base)):
                number = link["exchange_id"]
                if (source,number) not in supplied:
                    omitted[source,number] = {"id":number,"path":path_names(tree, link["node"]),"base":base}
    return sorted(omitted.values(),key=lambda row:row["path"])


def plans(db, tree, rows):
    source = namespace(db)
    local = {opaque(source+key):key for key in tree}
    mappings = {(r["source"],r["exchange_id"]):r for r in db.execute("SELECT * FROM research_exchange_nodes")}
    ids = [meta for row in rows if (meta:=parse_id(row))]
    repeats = Counter((meta[0],meta[1]) for meta in ids)
    supplied = {(meta[0],meta[1]):row for row in rows if (meta:=parse_id(row))}
    by_path = {tuple(map(name_key, path_names(tree, key))):key for key in tree}
    snapshots = {}
    out = []
    for raw in rows:
        row = dict(raw)
        out.append(row)
        if row["error"] or "exchange" not in row:
            continue
        if not (meta := parse_id(row)):
            row["error"] = "体系来源、版本或编号无效；新增行请留空编号列。"
            continue
        origin,key,parent,base_ver = meta
        link = mappings.get((origin,key))
        if repeats[origin,key] > 1:
            row["error"] = "重复节点编号。"
            continue
        if bool(parent) != (len(row["path"]) > 1) or parent == key:
            row["error"] = "父编号或层级不符。"
            continue
        parent_row = supplied.get((origin,parent))
        if parent_row and tuple(map(name_key,parent_row["path"])) != tuple(map(name_key,row["path"][:-1])):
            row["error"] = "父行路径不一致，移动请先在分类体系中预览影响。"
            continue
        if (not isinstance(row["attrs"],dict) or set(row["attrs"])-RULE_FIELDS
                or row["active"] not in (0,1)):
            row["error"] = "包含无法交换的属性。"
            continue
        incoming = {"name":row["path"][-1],"active":int(row["active"]),"attrs":row["attrs"]}
        match = local.get(key) if origin == source else link["node"] if link else None
        parent_link = mappings.get((origin,parent))
        expected_parent = local.get(parent) if origin == source else parent_link["node"] if parent_link else None
        if expected_parent and not parent_row and (
                tuple(map(name_key, path_names(tree, expected_parent))) != tuple(map(name_key,row["path"][:-1]))):
            row["error"] = "父路径已改变，请核对当前父级。"
            continue
        if origin == source:
            if base_ver not in snapshots:
                record = fetch_one(db, "SELECT snapshot FROM research_versions WHERE id=?", (base_ver,))
                snapshots[base_ver] = {node["id"]:node for node in json.loads(record[0])} if record else {}
            if not (original := snapshots[base_ver].get(match)):
                row["error"] = "该编号在本库导出版本中不存在。"
                continue
            previous = descriptor(original)
        elif link:
            if base_ver < link["source_version"]:
                row["error"] = "该来源版本早于本库已接受的版本。"
                continue
            previous = json.loads(link["baseline"])
        else:
            previous = None
        current_path = tuple(map(name_key,row["path"]))
        collision = by_path.get(current_path)
        if match:
            existing = tree[match]
            if not row.get("active_supplied"):
                incoming["active"] = previous["active"]
            if (existing["level"] != len(current_path)-1
                    or (parent and expected_parent not in tree) or (collision and collision != match)):
                row["error"] = "父级或名称冲突，请在体系中单独裁决。"
                continue
            moving = existing["parent"] != expected_parent
            if moving:
                baseline_parent = (opaque(source+original["parent"]) if original["parent"] else "") if origin == source else previous.get("parent")
                reverse = (opaque(source+existing["parent"]) if origin == source else next(
                    (item["exchange_id"] for item in mappings.values() if item["source"] == origin and item["node"] == existing["parent"]),None))
                if parent == baseline_parent:
                    moving = False
                elif reverse != baseline_parent or expected_parent is None:
                    row["error"] = "文件与库的父级已分叉，请在体系中单独裁决。"
                    continue
                else:
                    if (conflict := move_conflict(db,tree,match,expected_parent)):
                        row["error"] = "存在历史引用或目标停用，请在体系中单独预览移动。"
                        row["move_conflict"] = conflict
                        continue
            merged, conflicts = merge_values(previous,descriptor(existing),incoming)
            if conflicts:
                row["error"] = "文件与库同时修改："+"、".join(conflicts)
                continue
            row["operation"] = "移动" if moving else "更新" if merged != descriptor(existing) else "复用"
            row["target"] = match
            row["destination"] = expected_parent
            row["merged"] = merged
            incoming_attrs = previous["attrs"] | incoming["attrs"]
            row["baseline"] = incoming | {"parent":parent,"attrs":{k:v for k,v in incoming_attrs.items() if v != CLEAR}}
            continue
        if not parent_row and parent and not expected_parent:
            row["error"] = "缺少父编号。"
            continue
        if collision and descriptor(tree[collision]) != incoming:
            row["error"] = "同名节点与文件属性冲突。"
            continue
        if collision and any(r["source"] == origin and r["node"] == collision for r in mappings.values()):
            row["error"] = "同名节点已绑定该来源的其他编号。"
            continue
        row["operation"] = "复用" if collision else "新增"
        row["baseline"] = incoming | {"parent":parent}
    return out


def apply_exchange(db, tree, rows, selected):
    prepared = plans(db,tree,rows)
    selected_rows = [row for row in prepared if row["line"] in selected]
    require(len(selected_rows) == len(selected) and not any(row["error"] for row in selected_rows),
            "所选文件行有冲突，请重新预览。")
    chosen = {(meta[0],meta[1]) for row in selected_rows if (meta:=parse_id(row))}
    source = namespace(db)
    changes, additions = [], []
    for row in selected_rows:
        if not (meta := parse_id(row)):
            additions.append(row)
            continue
        origin,key,parent,_ = meta
        if origin != source and parent and not fetch_one(db,
            "SELECT 1 FROM research_exchange_nodes WHERE source=? AND exchange_id=?", (origin,parent)):
            require((origin,parent) in chosen,"请同时选择文件中的父级行。")
        if row["operation"] in ("更新","移动"):
            existing = tree[row["target"]]
            values = row["merged"]
            attrs = {k:v for k,v in existing["attrs"].items() if k not in portable_attrs(existing)}
            if row["operation"] == "移动":
                db.execute("UPDATE research_nodes SET parent=?,name=?,norm=? WHERE id=?",
                           (row["destination"],values["name"],name_key(values["name"]),row["target"]))
            changes.append(dict(id=row["target"], name=values["name"],active=values["active"],attrs=attrs|values["attrs"]))
        elif not row.get("target"):
            additions.append(row)
    publish(db,nodes(db),{"rows":sorted(additions,key=lambda row:len(row["path"])),"changes":changes},baseline=tree)
    final_tree = nodes(db)
    by_path = {tuple(map(name_key, path_names(final_tree, key))):key for key in final_tree}
    for row in selected_rows:
        meta = parse_id(row)
        if not meta or meta[0] == source:
            continue
        origin,key,_,version = meta
        target = row.get("target") or by_path[tuple(map(name_key,row["path"]))]
        db.execute("""INSERT INTO research_exchange_nodes(source,exchange_id,node,baseline,source_version)
            VALUES(?,?,?,?,?) ON CONFLICT(source,exchange_id) DO UPDATE SET
            baseline=excluded.baseline,source_version=excluded.source_version""",
            (origin,key,target,dump(row["baseline"]),version))
