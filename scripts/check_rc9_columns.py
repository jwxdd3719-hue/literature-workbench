"""Synthetic two-page PDF, interleaved content streams. Check semantic reading order."""
import json
import sys
from pathlib import Path
import pymupdf

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from app.pdf import tex_source
from app import tex_planning

out=Path(sys.argv[1])
out.mkdir(exist_ok=False,parents=True)
source=out/"columns.pdf"
with pymupdf.open() as doc:
    for page in range(2):
        p=doc.new_page(width=600,height=800)
        if not page:
            p.insert_text((50,60),"Synthetic Evidence and Study Design",fontsize=19,fontname="hebo")
            p.insert_text((50,95),"1 Methods",fontsize=14,fontname="hebo")
        for n in range(12):
            for side,x in (("Right",320),("Left",50)):
                p.insert_text((x,135+45*n),f"{side} sample {page*12+n+1} describes the effect on income.",fontsize=10)
        p.insert_text((50,738),"1. The sample excludes firms without records.",fontsize=8)
        p.insert_text((265,780),f"Study Report | Page {page+1}",fontsize=8)
    doc.save(source)
plan=tex_source.plan(source)
items=plan["items"]
(out/"plan.json").write_text(json.dumps(items,ensure_ascii=False,indent=1),encoding="utf8")
ordered=" ".join(i["source"] for i in items)
rows=[f"{side} sample {pg*12+n+1} describes" for pg in range(2) for side in ("Left","Right") for n in range(12)]
positions=[ordered.find(k) for k in rows]
print("items",len(items),"ordered",positions==sorted(positions),"unique",sum(ordered.count(k)==1 for k in rows),"/",len(rows))
print("footnotes retained",ordered.count("excludes firms"),"kinds",sorted(set(i["kind"] for i in items)))
print("positions",positions)
print("batches",list(map(len,tex_planning.request_groups([i for i in items if i["translate"]]))))
assert len({i["id"] for i in items})==len(items)
assert all(ordered.count(k)==1 for k in rows)
assert positions==sorted(positions)
assert ordered.count("excludes firms")==2
assert "Study Report" not in ordered
assert sum(i["kind"]=="footnote" and i["translate"] for i in items)==2
