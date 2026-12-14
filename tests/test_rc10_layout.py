"""Explicit page review in the generated and direct whole-paper paths."""
import json
from app import db
from test_rc10 import client, seed, response, LIMITS, submit
from test_tex_tasks import wait, model_reply


def set_issue(root, issue):
    with db.connect(root) as con:
        plan=json.loads(con.execute("select plan_json from tex_tasks").fetchone()[0])
        plan["items"][0]["issues"]=[issue]
        con.execute("update tex_tasks set plan_json=?",(db.dump(plan),))


def test_layout_ack_bound_to_plan(tmp_path):
    calls=[]
    def reply(request):
        calls.append(1)
        data=json.loads(json.loads(request.content)["messages"][1]["content"])
        return response(dict(snapshot=data["snapshot"],approved=["0","1"],changes=[],
                             uncertain=[dict(id="2",type="term",reason="复核")]))
    with client(tmp_path,reply) as c:
        path=seed(c,tmp_path,3)
        def quote(**kw):
            return c.post(path+"/quote",json=body|kw).json()
        body=dict(action="final_review",limits=LIMITS)
        set_issue(tmp_path,"FORMULA_STRUCTURE_UNCERTAIN")
        blocked=quote()
        token=blocked["stages"][0]["layout_token"]
        assert token and blocked["batches"]==0
        assert c.patch(path,json=body|dict(quote=blocked["quote"])).status_code==409
        assert quote(checked_layout=token,limits=dict(context=100,output=100))["batches"]==0
        allowed=quote(checked_layout=token)
        assert allowed["batches"]==1 and not calls
        set_issue(tmp_path,"TEXT_GAP")
        assert quote(checked_layout=token)["batches"]==0
        assert c.patch(path,json=body|dict(checked_layout=token,quote=allowed["quote"])).status_code==409
        set_issue(tmp_path,"TABLE_GRID_UNCERTAIN")
        assert quote(checked_layout=token)["batches"]==0 and not calls
        submit(c,path,body|dict(checked_layout=quote()["stages"][0]["layout_token"]))
        wait(c,path)
        assert len(calls)==1 and c.get(path+"/final").json()["runs"][0]["state"]=="pending"


def test_checked_regeneration(tmp_path):
    from test_tex_tasks import FIRST
    calls=[]
    def reply(request):
        data=json.loads(json.loads(request.content)["messages"][1]["content"])
        if "segments" in data:
            calls.append("translation")
            return model_reply([dict(id=i["id"],tex="我们评价这一模型。") for i in data["segments"]])
        if "understanding" not in data:
            calls.append("understanding")
            return response(dict(notes=[dict(topic="领域",text="网络",ids=["0"])],terms=[]))
        calls.append("final")
        return response(dict(snapshot=data["snapshot"],approved=["0","1"],changes=[],
                             uncertain=[dict(id="2",type="term",reason="复核")]))
    with client(tmp_path,reply) as c:
        path=seed(c,tmp_path,3)
        with db.connect(tmp_path) as con:
            con.execute("update tex_tasks set translation_binding=?",(FIRST.model_dump_json(),))
        set_issue(tmp_path,"GLYPH_LOSS")
        info=c.get(path[:-4]+"/reading").json()
        body=dict(action="regenerate",workflow="full",limits=LIMITS,generation=info["generation"],
                  fingerprint=info["files"]["original"]["version"],cost_limit=None)
        q=c.post(path+"/quote",json=body).json()
        assert [s["calls"] for s in q["stages"]]==[0,0]
        assert c.post(path[:-4]+"/translation",json=body|dict(quote=q["quote"])).status_code==409 and not calls
        submit(c,path,body|dict(checked_layout=q["stages"][0]["layout_token"]))
        status=wait(c,path)
        assert calls==["understanding","translation","final"],(calls,status["error"])
        assert c.get(path+"/final").json()["runs"][0]["state"]=="pending"
