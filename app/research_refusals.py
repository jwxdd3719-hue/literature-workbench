"""Paper-local negative choices for stable topics, terms and proposed names."""
import json

from .db import fetch_one
from .organization import name_key
from .research import path_names, require


def named(proposal):
    return "name:"+json.dumps([proposal["level"],proposal["parent"],name_key(proposal["name"])],
                              ensure_ascii=False,separators=(",",":"))


def targets(tree,result):
    labels={}
    ids=set(result.get("alternatives",[]))
    for link in result.get("links",[]):
        ids.add(link["topic"])
        ids.update(link.get("terms",[]))
    for key in sorted(ids):
        if key in tree:
            labels["node:"+key]=" › ".join(path_names(tree, key))
    for proposal in result.get("proposals",[]):
        labels[named(proposal)]=proposal["name"]
    return labels


def blocked_by_paper(db, papers):
    result = {}
    for paper, target in db.execute("""WITH RECURSIVE rejected(paper,target) AS (
        SELECT paper,target FROM research_target_refusals WHERE paper IN (SELECT value FROM json_each(?))
        UNION SELECT b.paper,'node:'||r.target FROM rejected b JOIN research_redirects r ON b.target='node:'||r.source)
        SELECT paper,target FROM rejected""", (json.dumps(list(papers)),)):
        result.setdefault(paper, set()).add(target)
    return result


def blocked(db, paper):
    return blocked_by_paper(db, [paper]).get(paper, set())


def visible(result,excluded):
    if not excluded: return result
    return result | {
        "links":[link|{"terms":[term for term in link["terms"] if "node:"+term not in excluded]}
                 for link in result.get("links",[]) if "node:"+link["topic"] not in excluded],
        "alternatives":[key for key in result.get("alternatives",[]) if "node:"+key not in excluded],
        "proposals":[proposal for proposal in result.get("proposals",[]) if named(proposal) not in excluded],
    }


def reject(db,paper,labels,batch=None):
    for key,label in labels.items():
        count=db.execute("INSERT OR IGNORE INTO research_target_refusals VALUES(?,?,?,?)",
                         (paper,key,label,batch)).rowcount
        if count:
            db.execute("INSERT INTO research_target_refusal_events(paper,target,action) VALUES(?,?,'reject')",(paper,key))


def prior_decisions(db,paper=None):
    return db.execute("""SELECT d.batch,d.paper,d.before_json,a.id,a.result,a.signature
        FROM research_decisions d JOIN research_suggestions a ON a.id=d.suggestion
        JOIN research_refusals r ON r.paper=d.paper AND r.batch=d.batch AND r.signature=a.signature
        WHERE d.action='reject' AND d.reversed=0 AND (? IS NULL OR d.paper=?) ORDER BY d.batch DESC""",(paper,paper))


def migrate_decisions(db):
    from .research import nodes
    tree=nodes(db)
    for row in prior_decisions(db):
        reject(db,row["paper"],targets(tree,json.loads(row["result"])),row["batch"])


def reconsider(db,tree,base,paper,key):
    require(db.execute("DELETE FROM research_target_refusals WHERE paper=? AND target=?",(paper,key)).rowcount,
            "所选拒绝项已不存在。")
    resume=[]
    for decision in prior_decisions(db,paper).fetchall():
        if key in targets(tree,json.loads(decision["result"])):
            db.execute("DELETE FROM research_refusals WHERE paper=? AND signature=?",(paper,decision["signature"]))
            resume.append((json.loads(decision["before_json"])[1],decision["id"]))
    for status,ident in resume:
        if db.execute("""UPDATE research_suggestions AS a SET status=? WHERE id=? AND status='rejected' AND version=?
            AND EXISTS (SELECT 1 FROM research_state s JOIN papers p ON p.id=s.paper WHERE s.paper=a.paper
                AND s.rev=a.rev AND s.epoch=a.epoch AND p.archived_at IS NULL AND p.version_state='ready')
            AND NOT EXISTS (SELECT 1 FROM research_suggestions b WHERE b.paper=a.paper
                AND b.status IN ('pending','conflict','insufficient'))""",(status,ident,base)).rowcount:
            break
    db.execute("INSERT INTO research_target_refusal_events(paper,target,action) VALUES(?,?,'reconsider')",(paper,key))


def change(db,tree,base,cmd):
    paper,key=cmd["paper"],cmd["target"]
    if cmd["action"]=="reject-target":
        suggestion=fetch_one(db, """SELECT a.result FROM research_suggestions a JOIN research_state s ON s.paper=a.paper
            JOIN papers p ON p.id=a.paper WHERE a.id=? AND a.paper=? AND a.version=? AND a.generation=?
            AND a.rev=s.rev AND a.epoch=s.epoch AND p.archived_at IS NULL AND p.version_state='ready'
            AND a.status IN ('pending','conflict','insufficient')""",(cmd["id"],paper,base,cmd["generation"]))
        require(suggestion,"建议内容已变化。")
        labels=targets(tree,visible(json.loads(suggestion["result"]),blocked(db,paper)))
        require(key in labels,"所选拒绝项已变化。")
        reject(db,paper,{key:labels[key]})
    else:
        reconsider(db,tree,base,paper,key)
    db.execute("""UPDATE research_suggestions SET generation=generation+1 WHERE paper=?
                  AND status IN ('pending','conflict','insufficient')""",(paper,))
    return True
