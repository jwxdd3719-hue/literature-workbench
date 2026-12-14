"""Resolve a research action to an ordered, bounded local selection."""
import json

from .db import fetch_one
from .library import list_papers
from .research import require

MAX_REVIEW = 5000
MAX_QUOTE = 500


def identifiers(values, maximum=MAX_REVIEW):
    require(isinstance(values,list) and len(values)<=maximum
            and all(type(value) is int and 0<value<2**63 for value in values),"论文清单无效或超出范围。")
    return list(dict.fromkeys(values))


def resolve(root, scope, maximum=MAX_REVIEW):
    kind=scope.get("kind")
    require(kind in ("selected","unclassified","collection","filter","domain","recheck"),"请确认批次范围。")
    excluded=set(identifiers(scope.get("exclude",[])))
    if kind=="selected" or kind=="recheck" and "papers" in scope:
        papers=identifiers(scope.get("papers",[]))
    else:
        options={}
        if kind=="collection":
            ids=identifiers([scope.get("collection")])
            options["collection_id"]=ids[0]
        elif kind=="domain":
            from .db import connect
            domain=scope.get("domain")
            with connect(root) as db:
                require(fetch_one(db, "SELECT 1 FROM research_nodes WHERE id=? AND level=0",(domain,)),
                        "请选择有效领域。")
            options["research_filter"]=json.dumps({"topics":[domain]})
        elif kind=="filter":
            options={k:v for k,v in scope.get("filters",{}).items() if k in (
                "category_id","tag_ids","query","title","author","collection_id","translation_state","tex_state","archived")}
            if "research" in scope.get("filters",{}):
                options["research_filter"]=json.dumps(scope["filters"]["research"])
        elif kind=="unclassified":
            options["category_id"]="uncategorized"
        else:
            options["research_filter"]=json.dumps({"mode":"manual"})
        # Count before limiting. No implicit truncation, even if filters or pages change later.
        result=list_papers(root,limit=MAX_REVIEW+1,ids_only=True,**options)
        require(result["total"]<=MAX_REVIEW,"范围超过 5000 篇，请缩小筛选范围。")
        papers=result["ids"]
    selected=sorted(set(papers)-excluded)
    require(0<len(selected)<=maximum,f"本批请选择 1 至 {maximum} 篇论文。")
    return selected
