import json,time
import httpx
from fastapi.testclient import TestClient
from app import db,research
from app.main import create_app
from app.config import Settings
from app.research_meter import Rate,Ledger
from test_model_roles import extra,MemoryProfile
from test_tex_tasks import apply,tex_path,wait,model_reply,translated
from test_research_model import run


def test_mixed_bindings(tmp_path):
    profile=MemoryProfile(tmp_path)
    primary=extra(profile)
    catalog=profile.connections
    catalog.select_role("primary",primary)
    old=catalog.bindings()[0]
    calls=[]
    def respond(request):
        body=json.loads(request.content)
        data=json.loads(body["messages"][1]["content"])
        calls.append(body["model"])
        if "items" in data:
            item=data["items"][0]
            answer=dict(id=item["id"],core=item["candidates"][0]["id"],status="matched",related=[],terms=[],alternatives=[],proposals=[])
            return httpx.Response(200,json={"choices":[{"finish_reason":"stop","message":{"content":json.dumps(dict(items=[answer]))}}],
                "usage":{"prompt_tokens":41,"completion_tokens":17,"total_tokens":58}})
        segments=data["segments"]
        if "tex" in segments[0]:
            return model_reply([dict(id=i["id"],issues=[]) for i in segments])
        return model_reply(list(map(translated,segments)))
    app=create_app(Settings(tmp_path,doi_enabled=False),desktop=True,model_transport=httpx.MockTransport(respond),model_connections=catalog)
    with TestClient(app) as client:
        path=tex_path(client)
        client.post(path).raise_for_status()
        apply(client,path,"start")
        state=wait(client,path)
        assert calls and set(calls)=={old.model}
        prior=len(calls)
        calls.clear()
        selected=[next(x["id"] for x in state["items"] if x["translate"])]
        for action,opts in [("retry",{}),("review",dict(deep=True))]:
            apply(client,path,action,ids=selected,**opts)
            wait(client,path)
        assert calls==[old.model]*2
        with db.connect(tmp_path) as c:
            research.publish(c,{},dict(rows=[dict(path=["test","networks"])]))
        gateway=app.state.research_model
        gateway.ledger=Ledger(tmp_path/"ledger.db")
        gateway.ledger.provision()
        gateway.rates[(primary.connection_id,primary.version,primary.model)]=Rate("test","CNY",20000,900000,100,int(time.time())+600,1024,20000)
        run(gateway,[1])
        for url in ["/api/v1/papers","/api/v1/research","/api/v1/papers/1/workspace-detail",path]:
            client.get(url).raise_for_status()
        assert calls==[old.model,old.model,primary.model]
        with db.connect(tmp_path) as c:
            assert c.execute("SELECT count(*) FROM tex_usage").fetchone()[0]==2+prior
            assert c.execute("SELECT count(*) FROM research_calls WHERE usage IS NOT NULL").fetchone()[0]==1

