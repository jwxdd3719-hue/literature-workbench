"""Group draft names; only an explicit command may publish one node."""
from .organization import name_key
from .research import path, publish, require
from .research_classification import PROTOCOL
from .research_review import digest, pending, words


def candidate_groups(db):
    groups = {}
    for item in pending(db):
        for proposal in item.get("proposals",[]):
            key = digest([PROTOCOL,proposal["level"],proposal["parent"],name_key(proposal["name"])])
            group = groups.setdefault(key,proposal|{"id":key,"papers":{}})
            group["papers"][item["paper"]] = {"id":item["paper"],"title":item["title"],"suggestion":item["id"]}
    ignored = {row[0] for row in db.execute("SELECT signature FROM research_ignored")}
    results = []
    for group in groups.values():
        papers = sorted(group["papers"].values(),key=lambda p:p["id"])
        signature = digest([group["id"],[paper["id"] for paper in papers]])
        if signature not in ignored:
            results.append(group|{"papers":papers,"signature":signature})
    return sorted(results,key=lambda row:(row["level"],-len(row["papers"]),row["name"]))


def decide(db,tree,cmd):
    group = next((g for g in candidate_groups(db) if g["id"]==cmd["id"]),None)
    require(group and cmd["signature"]==group["signature"],"候选或支持论文已改变，请重新审阅。")
    if cmd["action"] == "candidate-ignore":
        db.execute("INSERT OR IGNORE INTO research_ignored VALUES(?)",(group["signature"],))
        return True
    parent = group["parent"] or cmd.get("parent")
    level = group["level"]
    ancestors = path(tree,parent) if parent in tree else []
    require(ancestors and ancestors[-1]["level"]==level-1 and all(n["active"] for n in ancestors),
            "请选择有效父级。")
    name = cmd["name"].strip()
    norm = name_key(name)
    require(norm and len(name)<=120 and name.isprintable(),"候选名称无效。")
    require(not any(n["parent"]==parent and norm in {
        n["norm"],*words(n["attrs"].get("别名","")),*words(n["attrs"].get("英文名",""))}
        for n in tree.values()),"名称与现有主题或别名重复，请重新选择。")
    publish(db,tree,{"rows":[{"path":[n["name"] for n in ancestors]+[name]}]})
    return {"papers":[p["id"] for p in group["papers"]],"version_changed":True}
