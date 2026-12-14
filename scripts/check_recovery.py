"""Offline acceptance. Pass a backup restored into a disposable directory."""
import sys, json, re, shutil, tempfile, hashlib
from pathlib import Path
import httpx
from dataclasses import replace
from fastapi.testclient import TestClient

project = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(project), str(project/"tests")]
from app import db, ref_tex
from app.main import create_app
from app.config import Settings
from test_tex_tasks import wait, model_reply, MockCatalog

class Local(MockCatalog):
    def resolve(self, binding, settings):
        return replace(settings,model_name=binding.model,model_base_url="https://api.deepseek.com",model_api_key="offline")

def mock(s):
    markers = re.findall(r"\[\[LWX*\d+\]\]",s["source"])
    return dict(id=s["id"],tex="隔离测试文本"+s["id"][:5]+"。"+("本段只用于检验文档排版，"*(len(s["source"])//55))+" ".join(markers))

def run(base):
    with tempfile.TemporaryDirectory(dir=base.parent) as tmp:
        root=Path(tmp)/"copy"
        shutil.copytree(base,root)
        with db.connect(root) as con:
            task=next(r for r in con.execute("select * from tex_tasks") if "procurement networks" in json.loads(r["plan_json"])["title"].lower())
            pid=task["paper_id"]
            plan=json.loads(task["plan_json"])
            ref_tex.refresh(con,pid,plan)
            refs=plan["references"]
            assert len(refs)==59 and all(r["locations"] and r["raw_citation"] for r in refs)
            assert len({r["raw_citation"] for r in refs})==59
            print("references",len(refs),"pages",sorted(set(loc["page"] for r in refs for loc in r["locations"])))
        path=f"/api/v1/papers/{pid}/tex"
        calls=[]
        def reply(request):
            data=json.loads(request.content)
            assert data["thinking"]=={"type":"disabled"}
            segments=json.loads(data["messages"][1]["content"])["segments"]
            calls.append([s["id"] for s in segments])
            rows=[mock(s) for s in segments]
            return model_reply(rows[:3],"length",truncate=True) if len(calls)==1 else model_reply(rows)
        def client():
            return TestClient(create_app(Settings(root,doi_enabled=False),desktop=True,model_connections=Local(),model_transport=httpx.MockTransport(reply)))
        def submit(c,state,action):
            q=c.post(path+"/quote",json=dict(action=action)).json()
            body=dict(action=action,ids=q["ids"],binding=state["translation"],generation=state["generation"],quote=q["quote"])
            print(action,len(q["ids"]),q["batches"])
            c.patch(path,json=body).raise_for_status()
            assert c.patch(path,json=body).status_code==409
            return wait(c,path)
        with client() as c:
            state=c.get(path).json()
            old={i["id"]:i["tex"] for i in state["items"] if i["translate"] and i["tex"]}
            ids=[i["id"] for i in state["items"] if i["translate"] and not i["tex"]]
            assert len(old)==137 and len(ids)==125 and old.keys().isdisjoint(ids)
            assert any(i["kind"]=="abstract" and i["id"] in old for i in state["items"])
            assert state["sample_ids"]==ids[:4]
            assert [i["page"] for i in state["items"] if i["id"] in ids[:4]]==[2,2,3,3]
            before=c.get(path[:-4]+"/reading").json()["files"]["draft"]["version"]
            assert not calls
            result=submit(c,state,"sample")
            print(result["error"],result["failed_count"])
            assert calls==[ids[:4]]
            assert sum(i["translate"] and bool(i["tex"]) for i in result["items"])==140
        with client() as c:
            state=c.get(path).json()
            assert len(calls)==1
            assert c.post(path+"/quote",json=dict(action="fill")).json()["ids"]==ids[3:]
            result=submit(c,state,"fill")
            print("end",result["state"],result["error"],len(calls),result["reference_count"],result["readable"]!=before)
            assert [k for batch in calls[1:] for k in batch]==ids[3:]
            assert all(i["tex"]==old[i["id"]] for i in result["items"] if i["id"] in old)
            assert result["reference_count"]==59 and result["readable"]!=before
            assert all(i["tex"] for i in result["items"] if i["translate"])
            assert c.get(path[:-4]+"/reading/history/"+before).is_success
            print("PASS 137 -> 140 -> 262",len(result["issues"]))
if __name__=="__main__":
    run(Path(sys.argv[1]).resolve())
