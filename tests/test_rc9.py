"""Offline RC9 recovery. Run from the RC9 source via scripts/test_offline.py."""
import sys, os
from pathlib import Path
sys.path.insert(0, str(Path.cwd()/"tests"))
import json, httpx, pytest
from fastapi.testclient import TestClient
from app import db,tex_planning
from app.config import Settings
from app.main import create_app
from test_tex_model_connections import MemoryProfile
from test_tex_tasks import tex_path, translated, model_reply, wait

@pytest.mark.parametrize("first",["repair_stage","skip_stage"])
def test_scoped_resume(tmp_path,first):
    calls = []
    audit = Path(os.environ.get("RC9_RUN", tmp_path/"diagnostics/translation"))
    def reply(request):
        data = json.loads(request.content)
        segments = json.loads(data["messages"][1]["content"])["segments"]
        calls.append([s["id"] for s in segments])
        rows = [translated(s) for s in segments]
        if len(calls)==2:
            # Four different deliberate faults. No real request or paper.
            rows[1]["tex"] = "English only."
            rows[10]["tex"] += "[[LW9999]]"
            rows[12]["tex"] += "The synthetic example is used for local testing."
            rows.pop(13)
        assert list(audit.glob("*/events.jsonl"))
        from app.pdf import tex_writer
        evidence=[]
        for item in segments:
            source=dict(kind="body",source=item["source"],markers={})
            raw=next((r["tex"] for r in rows if r["id"]==item["id"]),None)
            clean=None
            try:
                if raw is None: raise ValueError("MISSING")
                clean=tex_writer.validate_fragment(source,raw)
                checks=tex_planning.content_metrics(source,clean)
            except (ValueError,TypeError) as error:
                checks=str(error) if raw else "MISSING"
            evidence.append(dict(id=item["id"],source=source["source"],clean=clean,checks=checks))
        with (audit/"synthetic.jsonl").open("a", encoding="utf8") as log:
            log.write(json.dumps(dict(mode=first,inputs=segments, candidates=rows, evidence=evidence),ensure_ascii=False)+"\n")
        return model_reply(rows)
    p = MemoryProfile(tmp_path)
    p.update(base_url="https://api.openai.com/v1", model_name="gpt-6.2-sol")
    def app():
        return TestClient(create_app(Settings(tmp_path, doi_enabled=False), desktop=True,
                     model_connections=p.connections, model_transport=httpx.MockTransport(reply)))
    with app() as c:
        path = tex_path(c)
        tid = c.post(path).json()["id"]
        with db.connect(tmp_path) as con:
            plan = json.loads(con.execute("select plan_json from tex_tasks").fetchone()[0])
            seed = next(i for i in plan["items"] if i["kind"]=="body")
            sizes = [2,17,5,53,51,36,71,24,3]
            items = [dict(seed,id=f"{ch}-{i}",chapter=ch,subsection=0,markers={},
                          prompt_source="The synthetic example is used for local testing. "*8)
                     for ch,n in enumerate(sizes) for i in range(n)]
            plan["items"] = items
            con.execute("delete from tex_items where task_id=?", (tid,))
            con.executemany("insert into tex_items(task_id,item_id,ordinal,status) values(?,?,?,'missing')",
                            [(tid,s["id"],k) for k,s in enumerate(items)])
            con.execute("update tex_tasks set started=1,plan_json=? where id=?", (json.dumps(plan),tid))
        info = c.get(path[:-4]+"/reading").json()
        body = dict(action="regenerate",cost_limit=None,generation=info["generation"],
                    fingerprint=info["files"]["original"]["version"])
        q = c.post(path+"/quote",json=body).json()
        assert q["batches"] == 12 and len(q["ids"]) == 262
        c.post(path[:-4]+"/translation",json=body|dict(quote=q["quote"])).raise_for_status()
        result = wait(c,path)
        print("after mixed failures",result["state"],result["error"]["code"],result["regenerating"],result["failed_count"],list(map(len,calls)))
        assert result["state"]=="paused" and result["error"]["code"]=="MODEL_CONTENT"
        assert result["regenerating"]=={"total":262,"done":15} and result["failed_count"]==4
        assert list(map(len,calls))==[2,17]
        files = [audit/result["runs"][0]/"events.jsonl"]
        events = [json.loads(line) for path_ in files for line in path_.read_text(encoding="utf8").splitlines()]
        print([e["hits"] for e in events if e.get("hits")])
        assert [e["hits"] for e in events if e.get("hits")][-4:] == [["NO_CHINESE"],["MARKER"],["COPY"],["MISSING"]]
        with db.connect(tmp_path) as con:
            assert con.execute("select count(*) from tex_issues where origin='request'").fetchone()[0]==0
            saved={r[0] for r in con.execute("select item_id from retranslation_items where tex is not null")}
    with app() as c:
        assert result["unsent_count"]==243
        failed = [i["id"] for i in result["items"] if i["stage"]["state"]=="failed"]
        unsubmitted = [i["id"] for i in result["items"] if i["stage"]["state"]=="unsent"]
        assert len(calls)==2
        for mode in ([first,"skip_stage"] if first=="repair_stage" else [first,"repair_stage"]):
            req=dict(action=mode,cost_limit=None)
            quote=c.post(path+"/quote",json=req).json()
            assert quote["ids"]==(failed if mode=="repair_stage" else unsubmitted)
            n=len(calls)
            req.update(quote=quote["quote"])
            c.patch(path,json=req).raise_for_status()
            result=wait(c,path)
            assert result["state"]=="paused"
            assert [k for group in calls[n:] for k in group]==quote["ids"]
            assert c.patch(path,json=req).status_code==409
            print(mode,len(quote["ids"]),list(map(len,calls[n:])),result["regenerating"])
        stage=result["items"][0]["stage"]
        manual=dict(action="edit_stage",ids=[result["items"][0]["id"]],revision=stage["revision"],
                    operation_id=stage["operation"],tex="本轮人工校订")
        c.patch(path,json=manual).raise_for_status()
        assert c.patch(path,json=manual).status_code==409
        body=dict(action="resume",cost_limit=None)
        q=c.post(path+"/quote",json=body).json()
        print("after reopen",len(calls),"resume scope",len(q["ids"]),"batches",q["batches"])
        assert len(calls)==13 and not q["ids"]
        c.patch(path,json=body|dict(quote=q["quote"])).raise_for_status()
        result=wait(c,path)
        print("after mock resume",result["state"],list(map(len,calls[2:])))
        assert len(calls)==13 and not saved.intersection(k for group in calls[2:] for k in group)
        assert result["items"][0]["tex"]=="本轮人工校订"
        assert result["state"]=="compiled" and all(i["tex"] for i in result["items"])

def test_valid_citations_misclassified():
    citation="(Adams et al., 2018; Baker et al., 2019; Clark et al., 2020)"
    tex_planning.check_content({"source":"Prior studies agree "+citation},"先前研究结论一致"+citation)
    print("citation-only overlap accepted")
