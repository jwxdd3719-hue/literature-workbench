import json, httpx
from fastapi.testclient import TestClient
from app import db
from app.config import Settings
from app.main import create_app
from test_tex_model_connections import MemoryProfile
from test_tex_tasks import tex_path, translated, model_reply, wait


def test_full_chapters_mock_gpt(tmp_path):
    calls = []
    def reply(request):
        data = json.loads(request.content)
        segments = json.loads(data["messages"][1]["content"])["segments"]
        calls.append([s["id"] for s in segments])
        assert len({key.split("-")[0] for key in calls[-1]}) == 1
        assert data["max_completion_tokens"] <= 24576
        return model_reply([translated(s) for s in segments])

    profile = MemoryProfile(tmp_path)
    profile.update(base_url="https://api.openai.com/v1", model_name="gpt-6.2-sol")
    with TestClient(create_app(Settings(tmp_path, doi_enabled=False), desktop=True,
                    model_connections=profile.connections, model_transport=httpx.MockTransport(reply))) as c:
        path = tex_path(c)
        tid = c.post(path).json()["id"]
        with db.connect(tmp_path) as con:
            plan = json.loads(con.execute("select plan_json from tex_tasks").fetchone()[0])
            seed = next(i for i in plan["items"] if i["kind"]=="body")
            sizes = [2,17,5,53,51,36,71,24,3]
            items = [dict(seed, id=f"{ch}-{i}", chapter=ch, subsection=0,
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
        print(result["state"],result["error"],[len(g) for g in calls])
        assert len(calls)==12 and [k for group in calls for k in group]==q["ids"]
        assert result["usage"]["retry"]["api"]["requests"]==12
        assert all(i["tex"] for i in result["items"])
