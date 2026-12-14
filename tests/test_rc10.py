import json
import os
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from app import db,tex_tasks,tex_final_review as whole,desktop_backup
from app.config import Settings
from app.main import create_app
from test_tex_tasks import MockCatalog,tex_path,wait,translated,model_reply
from test_research_core import old,insert_papers
from test_accuracy_pairs import pairs

LIMITS=dict(context=1050000,output=128000)


def response(obj,finish="stop"):
    return httpx.Response(200,json=dict(choices=[dict(finish_reason=finish,message=dict(content=json.dumps(obj)))],
        usage=dict(prompt_tokens=300,completion_tokens=50,total_tokens=350,completion_tokens_details=dict(reasoning_tokens=10))))


def client(root,respond):
    return TestClient(create_app(Settings(root,doi_enabled=False),desktop=True,model_connections=MockCatalog(),
                                 model_transport=httpx.MockTransport(respond)))


def submit(c,path,body):
    q=c.post(path+"/quote",json=body)
    q.raise_for_status()
    print("preflight",q.json()["stages"])
    body["quote"]=q.json()["quote"]
    result=c.patch(path,json=body) if body["action"]=="final_review" else c.post(path[:-4]+"/translation",json=body)
    assert result.status_code<300,result.text


def seed(c,root,n=262):
    path=tex_path(c)
    c.post(path).raise_for_status()
    with db.connect(root) as con:
        plan=json.loads(con.execute("select plan_json from tex_tasks").fetchone()[0])
        item=next(r for r in plan["items"] if r["kind"]=="body")
        plan["items"]=[dict(item,id=str(i),chapter=i//30,source="We evaluate this model.",prompt_source="We evaluate this model.",markers={}) for i in range(n)]
        con.execute("delete from tex_items")
        con.execute("update tex_tasks set started=1,plan_json=?",(db.dump(plan),))
        for i in range(n):
            con.execute("insert into tex_items values(1,?,?,0,'missing')",(str(i),i))
            tex_tasks.save_revision(con,1,str(i),"我们评价这一模型。","manual" if i==1 else "model")
    return path


@pytest.mark.parametrize("case",["correct","timeout","length","invalid","duplicate","order","missing","extra","lock","danger","stale","numeric","marker","capacity","unknown"])
def test_once(tmp_path,case):
    calls=[]
    def respond(req):
        data=json.loads(json.loads(req.content)["messages"][1]["content"])
        ids=[r["id"] for r in data["rows"]]
        assert ids==list(map(str,range(262))) and all(r["tex"]=="我们评价这一模型。" for r in data["rows"])
        calls.append(ids)
        if case=="timeout":raise httpx.ReadTimeout("sk-fake-key")
        if case=="invalid":return response([])
        if case=="stale":
            with db.connect(tmp_path) as con:
                tex_tasks.save_revision(con,1,"2","人工修改。","manual")
        edits=["0","131","261"]
        if case=="lock":edits.append("1")
        ok=[k for k in ids if k not in edits]
        if case=="duplicate":ok.append(ok[0])
        if case=="order":ok.reverse()
        if case=="extra":ok.append("900")
        if case=="missing":ok.pop(100)
        changes=[dict(id=k,reason="措辞",type="style",tex="我们评估这一模型。") for k in edits]
        changes[0]["tex"]+={"danger":r"\input{evil}","numeric":"99","marker":"[[LW0001]]"}.get(case,"")
        return response(dict(snapshot=data["snapshot"],changes=changes,approved=ok,uncertain=[]),"length" if case=="length" else "stop")
    with client(tmp_path,respond) as c:
        path=seed(c,tmp_path)
        body=dict(action="final_review",limits=LIMITS,auto_style=True)
        blocked=case in ("capacity","unknown")
        if blocked:
            body["limits"]={} if case=="unknown" else dict(context=2000,output=1000)
            q=c.post(path+"/quote",json=body).json()
            assert q["batches"]==0 and q["stages"][0]["blocked"]
            assert c.patch(path,json=body|dict(quote=q["quote"])).status_code==409
        else:
            submit(c,path,body)
            assert c.patch(path,json=body).status_code==409
            status=wait(c,path)
            result=c.get(path+"/final").json()
            print(case,len(calls),result["runs"],status["error"])
            assert result["runs"][0]["sent"]==1
            assert all(i["tex"]=="我们评价这一模型。" or case=="stale" and i["id"]=="2" for i in status["items"])
            if case in ("correct","danger","numeric","marker"):
                assert len(result["rows"])==262
                assert [r["ordinal"] for r in result["rows"] if not r["decision"]]==[1,132,262]
                assert bool(result["rows"][0]["fault"])==(case!="correct")
                assert not result["rows"][131]["fault"]
            else:
                assert result["runs"][0]["state"]=="failed" and not result["rows"]
    with client(tmp_path,respond) as c:
        assert len(calls)==int(not blocked)
        assert c.get(path).json()["state"]!="running"


def test_pipeline(tmp_path):
    calls=[]
    def respond(req):
        data=json.loads(json.loads(req.content)["messages"][1]["content"])
        if "segments" in data:
            assert data["understanding"]["notes"][0]["topic"]=="领域"
            calls.append("translate")
            return model_reply([translated(i) for i in data["segments"]])
        if "understanding" not in data:
            calls.append("understand")
            return response(dict(notes=[dict(topic="领域",text="网络",ids=[data["rows"][0]["id"]])],terms=[]))
        calls.append("final")
        ids=[r["id"] for r in data["rows"] if r["target"]]
        return response(dict(snapshot=data["snapshot"],approved=ids[1:-1],changes=[dict(id=ids[0],type="term",tex="网络研究的控制方法",reason="统一术语")],
                             uncertain=[dict(id=ids[-1],type="conclusion",reason="需要人工确认")]))
    with client(tmp_path,respond) as c:
        path=tex_path(c)
        c.post(path).raise_for_status()
        info=c.get(path[:-4]+"/reading").json()
        body=dict(action="generate",workflow="full",limits=LIMITS,generation=info["generation"],fingerprint=info["files"]["original"]["version"],cost_limit=None)
        submit(c,path,body)
        task=wait(c,path)
        print(calls,task["error"])
        assert calls[0]=="understand" and calls[-1]=="final" and calls.count("final")==1 and "translate" in calls
        result=c.get(path+"/final").json()
        assert result["insight"] and task["readable"]
        op=result["runs"][0]["op"]
        for rev,(index,decision) in enumerate([(0,"accept"),(-1,"keep")]):
            req=dict(action="decide",operation_id=op,revision=rev,ids=[result["rows"][index]["item"]],decision=decision)
            c.patch(path,json=req).raise_for_status()
            assert c.patch(path,json=req).status_code==409
        count=len(calls)
        c.patch(path,json=dict(action="assemble",operation_id=op,revision=2)).raise_for_status()
        done=wait(c,path)
        assert done["readable"]!=task["readable"] and done["items"][0]["tex"]=="网络研究的控制方法"
        assert len(calls)==count
        print("versions",task["readable"],done["readable"])
        import shutil
        shutil.copyfile(tmp_path/"tex-artifacts"/"1"/done["readable"]/"translation.pdf",Path(os.environ.get("RC9_RUN", tmp_path))/"final.pdf")
        assert len(c.post(path+"/quote",json=body|dict(action="regenerate")).json()["stages"])==1


def test_rollback(tmp_path,monkeypatch):
    root,migrations=old(tmp_path,monkeypatch,28)
    insert_papers(root,1)
    desktop_backup.create(root,tmp_path/"before.zip")
    db.initialize(root)
    db.initialize(root)
    with db.connect(root) as con:
        assert con.execute("pragma user_version").fetchone()[0]==31
        assert not con.execute("select * from whole_runs").fetchall()
    desktop_backup.restore(tmp_path/"before.zip",tmp_path,"rollback")
    with db.connect(tmp_path/"rollback") as con:
        assert con.execute("pragma user_version").fetchone()[0]==28
        assert con.execute("select count(*) from papers").fetchone()[0]==1


def test_accuracy():
    samples=pairs+[
        ("下标","Use x_i.","使用 x_i。","使用 x_j。"),
        ("结论","The evidence does not support the claim.","证据不支持该判断。","证据支持该判断。"),
        ("衔接","However, prices rose.","然而价格上涨。","因此价格上涨。"),
        ("跨章术语","The spread widens.","利差扩大。","价差扩大。"),
        ("润色误改","The reform could reduce costs.","改革可能降低成本。","改革必然降低成本。"),
        ("引文","Smith (2019) reports results.","Smith (2019) 报告结果。","Jones (2019) 报告结果。"),
        ("单位","A gap of 4 percentage points.","差距为 4 个百分点。","差距为 4%。")]
    for name,src,good,bad in samples:
        item=dict(kind="body",source=src,markers={"[[LW0001]]":[]} if name=="公式" else {})
        terms=[("spread","利差")] if name=="跨章术语" else []
        whole.check(item,good,terms)
        with pytest.raises(ValueError):whole.check(item,bad,terms)
        print(name,"good accepted bad blocked")



def test_stop_unknown(tmp_path):
    import asyncio,time
    from threading import Event
    launched=Event()
    calls=[]
    async def delayed(request):
        calls.append(1)
        launched.set()
        await asyncio.sleep(100)
    with client(tmp_path,delayed) as c:
        path=seed(c,tmp_path,3)
        submit(c,path,dict(action="final_review",limits=LIMITS))
        assert launched.wait(5)
        c.patch(path,json={"action":"pause"}).raise_for_status()
        assert wait(c,path)["error"]["code"]=="MODEL_UNKNOWN"
    with client(tmp_path,delayed) as c:
        assert not c.get(path).json()["stage"]
        assert len(calls)==1


def test_auto_recompile(tmp_path,monkeypatch):
    calls=[]
    def reply(req):
        data=json.loads(json.loads(req.content)["messages"][1]["content"])
        ids=[r["id"] for r in data["rows"]]
        calls.append(1)
        return response(dict(snapshot=data["snapshot"],changes=[dict(id=ids[0],type="style",reason="删除句末句号",tex="我们评价这一模型")],
                             approved=ids[1:],uncertain=[]))
    with client(tmp_path,reply) as c:
        path=seed(c,tmp_path,3)
        with monkeypatch.context() as patch:
            patch.setattr(whole.tex_writer,"render",lambda *args:dict(pdf=None,zip=None,issues=[]))
            submit(c,path,dict(action="final_review",limits=LIMITS,auto_style=True))
            status=wait(c,path)
            assert status["error"]["code"]=="TEX_COMPILE_FAILED" and status["items"][0]["tex"].endswith("。")
        data=c.get(path+"/final").json()
        assert data["rows"][0]["decision"]=="auto"
        run=data["runs"][0]
        c.patch(path,json=dict(action="assemble",operation_id=run["op"],revision=run["revision"])).raise_for_status()
        done=wait(c,path)
        assert done["items"][0]["tex"]=="我们评价这一模型" and done["readable"]
        assert len(calls)==1


def test_frozen_fidelity_replay():
    # Evaluate the local acceptance layer against a frozen human-readable key, never an API success flag.
    samples=pairs
    report=dict(initial_errors=len(samples),correct_repairs=0,wrong_changes=0,false_positives=0,missed=0,unresolved=0)
    for name,source,good,bad in samples:
        item=dict(id="k",kind="body",source=source,markers={"[[LW0001]]":[]} if name=="公式" else {})
        for initial,candidate in ((bad,good),(good,bad)):
            data=dict(snapshot="fixture",rows=[dict(item,tex=initial,target=True,locked=False)],terms=[])
            answer=dict(snapshot="fixture",changes=[dict(id="k",type="style",reason="合成对照",tex=candidate)],approved=[],uncertain=[])
            result=list(whole.decisions(data,dict(items=[item]),answer,True))[0]
            if initial==bad:
                report["correct_repairs"]+=int(not result[-2])
                report["false_positives"]+=int(bool(result[-2]))
            else:
                report["wrong_changes"]+=int(bool(result[-1]))
                report["missed"]+=int(not result[-2])
    report["unresolved"]=len(samples)-report["correct_repairs"]
    print("Local candidate replay only",report)
    assert report["correct_repairs"]==14 and not report["missed"] and not report["wrong_changes"]



def test_full_chapter_transport(tmp_path):
    from test_tex_model_connections import MemoryProfile
    profile=MemoryProfile(tmp_path)
    profile.update(base_url="https://api.openai.com/v1",model_name="gpt-6.2-sol")
    calls=[]
    sent=[]
    def reply(request):
        payload=json.loads(request.content)
        data=json.loads(payload["messages"][1]["content"])
        if "segments" in data:
            calls.append(len(data["segments"]))
            assert data["understanding"]["notes"][0]["topic"]=="研究问题"
            sent.extend(r["id"] for r in data["segments"])
            return model_reply([translated(r) for r in data["segments"]])
        ids=[r["id"] for r in data["rows"]]
        if "understanding" not in data:
            calls.append("understand")
            return response(dict(notes=[dict(topic="研究问题",text="测试",ids=[ids[0]])],terms=[]))
        calls.append("final")
        assert ids==sent and len(set(ids))==262
        assert all(r["tex"] and r["source"]=="The synthetic example is used for local testing. "*8 for r in data["rows"])
        assert payload["max_completion_tokens"]>8192
        answer=dict(snapshot=data["snapshot"],approved=ids[:131]+ids[132:],changes=[],
                    uncertain=[dict(id=ids[131],type="logic",reason="合成中段待核对")])
        (Path(os.environ.get("RC9_RUN", tmp_path))/"synthetic-whole.json").write_text(db.dump(dict(input=data,answer=answer,calls=calls)),encoding="utf8")
        return response(answer)
    with TestClient(create_app(Settings(tmp_path,doi_enabled=False),desktop=True,model_connections=profile.connections,
                               model_transport=httpx.MockTransport(reply))) as c:
        path=tex_path(c)
        c.post(path).raise_for_status()
        with db.connect(tmp_path) as con:
            plan=json.loads(con.execute("select plan_json from tex_tasks").fetchone()[0])
            seed=next(i for i in plan["items"] if i["kind"]=="body")
            text="The synthetic example is used for local testing. "*8
            plan["items"]=[dict(seed,id=f"{ch}-{i}",chapter=ch,subsection=0,markers={},source=text,prompt_source=text)
                           for ch,n in enumerate([2,17,5,53,51,36,71,24,3]) for i in range(n)]
            con.execute("delete from tex_items")
            con.executemany("insert into tex_items values(1,?,?,0,'missing')",[(r["id"],i) for i,r in enumerate(plan["items"])])
            con.execute("update tex_tasks set plan_json=?",(db.dump(plan),))
        info=c.get(path[:-4]+"/reading").json()
        body=dict(action="generate",workflow="full",cost_limit=None,generation=info["generation"],fingerprint=info["files"]["original"]["version"])
        submit(c,path,body)
        status=wait(c,path)
        print("full 262 actual transport",calls,status["error"])
        assert calls[0]=="understand" and calls[-1]=="final" and len(calls)==14 and sum(calls[1:-1])==262
        assert len(c.get(path+"/final").json()["rows"])==262
        assert c.get(path+"/final?offset=131&limit=1").json()["rows"][0]["status"]=="uncertain"
        assert status["readable"] and status["error"]["code"]=="FINAL_PENDING"


def test_termbase_and_lock():
    data=dict(rows=[dict(id="a",source="The spread widens.",tex="利差扩大。",target=True,locked=True),
                    dict(id="b",source="The spread falls.",tex="价差下降。",target=True,locked=False)],
              terms=[["risk","风险"]],snapshot="fixture")
    notes=dict(notes=[dict(topic="领域",text="金融",ids=["a"])],
               terms=[dict(en="risk",zh="危险",ids=["a"]),dict(en="spread",zh="利差",ids=["a","b"])])
    data["understanding"]=whole.validate_notes(notes,data)
    assert [t["zh"] for t in data["understanding"]["terms"]]==["利差"]
    notes["notes"][0]["ids"]=["unknown"]
    with pytest.raises(ValueError):whole.validate_notes(notes,data)
    plan=dict(items=[dict(r,markers={},kind="body") for r in data["rows"]])
    out=dict(snapshot="fixture",approved=["a","b"],changes=[],uncertain=[])
    first,second=whole.decisions(data,plan,out,True)
    assert first[-1]=="keep" and second[-2]=="term" and not second[-1]
    out.update(approved=["b"],changes=[dict(id="a",type="style",tex="利差扩大",reason="去标点")])
    with pytest.raises(ValueError):list(whole.decisions(data,plan,out,True))


def test_recheck_interrupted_and_conflict(tmp_path):
    calls=[]
    with client(tmp_path,lambda r:calls.append(1)) as c:
        path=seed(c,tmp_path,4)
        with db.connect(tmp_path) as con:
            task=tex_tasks.task_row(con,1)
            data=whole.material(con,task,"final_review")[0]
            op=con.execute("insert into tex_operations(task_id,kind,state,remaining_json,dispatch_state) values(1,'final_review','running','[]','queued')").lastrowid
            answer=dict(snapshot=data["snapshot"],approved=["0","1","2"],changes=[],uncertain=[dict(id="3",type="term",reason="不确定")])
            con.execute("insert into whole_runs(op,task,authorization,contract,snapshot,sent,state,answer) values(?,1,'test',?,?,1,'checking',?)",
                        (op,db.dump(dict(auto=False)),data["snapshot"],db.dump(answer)))
            con.execute("update tex_tasks set state='running'")
    with client(tmp_path,lambda r:calls.append(1)) as c:
        assert c.get(path+"/final").json()["runs"][0]["state"]=="interrupted"
        c.patch(path,json=dict(action="recheck",operation_id=op,revision=0)).raise_for_status()
        assert len(c.get(path+"/final").json()["rows"])==4
        c.patch(path,json=dict(action="edit",ids=["3"],tex="人工校订。",revision=1)).raise_for_status()
        assert c.patch(path,json=dict(action="decide",ids=["3"],operation_id=op,revision=0,decision="accept")).status_code==409
        assert c.get(path).json()["items"][3]["tex"]=="人工校订。" and not calls
