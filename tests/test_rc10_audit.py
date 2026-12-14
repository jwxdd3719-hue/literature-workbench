"""Independent RC10 regression cases. Synthetic input and mock transport only."""
import json
import pytest
from app import db, tex_tasks, tex_final_review as whole, tex_planning
from test_rc10 import LIMITS, client, seed, response, submit
from test_tex_tasks import wait


@pytest.mark.parametrize("english,wrong,right", [
    ("Sales decreased.", "销售额增加。", "销售额减少。"),
    ("Sales rose by 4 percent.", "销售额上升了4个百分点。", "销售额增长了4%。"),
    ("The change is not significant.", "变化显著。", "变化不显著。"),
    ("The effect is statistically significant.", "影响不显著。", "影响在统计上显著。"),
    ("The rate did not increase.", "比率上升。", "比率未上升。"),
    ("Sales fell from 8 to 2.", "销售额从2降至8。", "销售额从8降至2。"),
])
def test_direction(english, wrong, right):
    assert not tex_planning.content_metrics({"source":english}, right)["hits"]
    assert tex_planning.content_metrics({"source":english}, wrong)["hits"]


@pytest.mark.parametrize("case", ["publish", "missing", "keep", "choice", "snapshot", "manual", "tamper"])
def test_gate(tmp_path,case):
    calls=[]
    def reply(request):
        calls.append(1)
        data=json.loads(json.loads(request.content)["messages"][1]["content"])
        result=response(dict(snapshot=data["snapshot"]+(" " if case=="snapshot" else ""),
                             approved=["0","1"],changes=[],uncertain=[dict(id="2",type="term",reason="复核")]))
        if case=="choice":
            payload=result.json()
            payload["choices"]*=2
            return type(result)(200,json=payload)
        return result
    with client(tmp_path,reply) as c:
        path=seed(c,tmp_path,3)
        if case=="keep":
            with db.connect(tmp_path) as con:
                tex_tasks.save_revision(con,1,"0","多出数字99。","model")
        submit(c,path,dict(action="final_review",limits=LIMITS))
        wait(c,path)
        run=c.get(path+"/final").json()["runs"][0]
        assert len(calls)==1
        if case in ("choice","snapshot"):
            assert run["state"]=="failed"
            return
        fields=dict(operation_id=run["op"],revision=run["revision"])
        if case=="publish":
            assert c.patch(path,json=dict(action="publish")).status_code==409
        elif case=="keep":
            assert c.patch(path,json=dict(**fields,action="decide",ids=["0"],decision="keep")).status_code==409
        else:
            def choose(decision):
                res=c.patch(path,json=dict(**fields,action="decide",ids=["2"],decision=decision,tex="人工文字。"))
                res.raise_for_status()
                fields["revision"]+=1
            if case=="manual":
                choose("manual")
                choose("keep")
                assert c.get(path+"/final").json()["rows"][2]["manual"]=="人工文字。"
                return
            choose("keep")
            with db.connect(tmp_path) as con:
                if case=="missing":
                    con.execute("delete from whole_decisions where item='1'")
                else:
                    con.execute("update whole_decisions set decision='accept',candidate='错误99' where item='1'")
            assert c.patch(path,json=dict(**fields,action="assemble")).status_code==409


def test_no_hidden_dispatch_on_resume(tmp_path):
    calls=[]
    with client(tmp_path,lambda r:calls.append(1)) as c:
        path=seed(c,tmp_path,3)
        stage=c.post(path+"/quote",json=dict(action="final_review",limits=LIMITS)).json()["stages"][0]
        with db.connect(tmp_path) as con:
            whole.enqueue(con,1,stage,"orphan",False)
            con.execute("update tex_tasks set state='paused'")
        body=dict(action="resume")
        quote=c.post(path+"/quote",json=body).json()
        assert quote["batches"]==0
        c.patch(path,json=dict(**body,quote=quote["quote"])).raise_for_status()
        wait(c,path)
        assert not calls and c.get(path+"/final").json()["runs"][0]["sent"]==0


def test_no_retry_of_manual(tmp_path):
    from test_tex_tasks import FIRST
    with client(tmp_path,lambda r:pytest.fail("unexpected dispatch")) as c:
        path=seed(c,tmp_path,3)
        body=dict(action="retry",ids=["1"],binding=FIRST.model_dump())
        assert c.post(path+"/quote",json=body).status_code==409
        assert c.patch(path,json=body).status_code==409


def test_same_size_knowledge_invalidates_quote(tmp_path):
    from test_tex_tasks import FIRST
    with client(tmp_path,lambda r:pytest.fail("unexpected dispatch")) as c:
        path=seed(c,tmp_path,3)
        with db.connect(tmp_path) as con:
            key=whole.context(con,tex_tasks.task_row(con,1))[2]
            notes=dict(notes=[dict(topic="方法",text="甲",ids=["0"])],terms=[])
            con.execute("insert into paper_insights(task,fingerprint,material) values(1,?,?)",(key,db.dump(notes)))
        body=dict(action="retry",ids=["0"],binding=FIRST.model_dump())
        q=c.post(path+"/quote",json=body).json()
        with db.connect(tmp_path) as con:
            con.execute("update paper_insights set material=replace(material,'甲','乙')")
        assert c.patch(path,json=dict(**body,quote=q["quote"])).status_code==409


def test_prior_dispatch_feedback(tmp_path):
    import httpx
    calls=[]
    def timeout(request):
        calls.append(1)
        raise httpx.ReadTimeout("synthetic")
    with client(tmp_path,timeout) as c:
        path=seed(c,tmp_path,3)
        body=dict(action="final_review",limits=LIMITS)
        submit(c,path,body)
        wait(c,path)
        q=c.post(path+"/quote",json=body).json()
        assert q["unknown"]==1 and q["stages"][0]["prior"]==1 and calls==[1]


def test_price_is_role_specific(tmp_path):
    from test_tex_tasks import REVIEW
    with client(tmp_path,lambda r:pytest.fail("unexpected dispatch")) as c:
        path=seed(c,tmp_path,3)
        with db.connect(tmp_path) as con:
            con.execute("update tex_tasks set translation_binding=?,input_rate=50,output_rate=40",
                        (tex_tasks.binding_json(REVIEW),))
        q=c.post(path+"/quote",json=dict(action="final_review",limits=LIMITS)).json()
        assert q["stages"][0]["cost"] is None and q["stages"][0]["rates"]==[None,None]


def test_wrong_pdf_never_labelled_draft(tmp_path):
    def reply(request):
        data=json.loads(json.loads(request.content)["messages"][1]["content"])
        return response(dict(snapshot=data["snapshot"],approved=["0","1"],changes=[],
                             uncertain=[dict(id="2",type="term",reason="复核")]))
    with client(tmp_path,reply) as c:
        path=seed(c,tmp_path,3)
        with db.connect(tmp_path) as con:
            con.execute("update tex_tasks set readable_version='old'")
        submit(c,path,dict(action="final_review",limits=LIMITS))
        wait(c,path)
        run=c.get(path+"/final").json()["runs"][0]
        assert run["state"]=="pending" and run["draft"] is None
