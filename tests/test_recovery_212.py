import asyncio
import json
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from fastapi.testclient import TestClient

from app import db, tex_tasks as tasks, tex_planning as plan
from app.main import create_app
from app.model_client import ModelClient, ModelError, GPT6
from app.config import Settings
from app.pdf import tex_writer
from test_tex_tasks import MockCatalog, tex_path, apply, wait, model_reply, translated, FIRST


@pytest.mark.parametrize("name",sorted(GPT6) + ["deepseek-flash"])
def test_official_shapes(tmp_path,name):
    gpt=name in GPT6
    def respond(r):
        body=json.loads(r.content)
        if gpt:
            assert body["max_completion_tokens"]==4096 and "max_tokens" not in body
            assert body["response_format"]["json_schema"]["strict"]
            assert body["reasoning_effort"]==("none" if name.endswith(("luna","terra")) else "low")
            assert not {"temperature","thinking","top_p"} & body.keys()
        else:
            assert body["thinking"]=={"type":"disabled"} and body["max_tokens"]==4096
            assert body["response_format"]=={"type":"json_object"}
        return model_reply([])
    async def exercise():
        c=ModelClient(Settings(tmp_path,model_base_url="https://api.openai.com/v1" if gpt else "https://api.deepseek.com",
                      model_name=name,model_api_key="test"),httpx.MockTransport(respond))
        for schema in (plan.TranslationOutput,plan.ReviewOutput):
            await c.complete("JSON",{},schema,partial_field="segments",max_output_tokens=4096)
        await c.close()
    asyncio.run(exercise())


@pytest.mark.parametrize("status,code",[(401,"MODEL_AUTH"),(402,"MODEL_QUOTA"),(404,"MODEL_NOT_FOUND"),
    (429,"MODEL_RATE_LIMITED"),(503,"MODEL_UNAVAILABLE"),(400,"MODEL_ENDPOINT")])
def test_errors(status,code):
    with pytest.raises(ModelError) as e:
        ModelClient._response(httpx.Response(status),{},"segments")
    assert e.value.code==code


@pytest.mark.parametrize("failure",["MODEL_NETWORK","MODEL_TIMEOUT","MODEL_JSON","MODEL_MARKER","MODEL_ORDER"])
def test_interrupt_reopen_confirm_only(tmp_path,monkeypatch,failure):
    monkeypatch.setattr(tex_writer,"preflight",lambda:None)
    calls=[]
    def reply(r):
        entries=json.loads(json.loads(r.content)["messages"][1]["content"])["segments"]
        calls.append([s["id"] for s in entries])
        rows=[translated(i) for i in entries]
        if len(calls)==1:
            if failure=="MODEL_NETWORK":raise httpx.ConnectError("test")
            if failure=="MODEL_TIMEOUT":raise httpx.ReadTimeout("test")
            if failure=="MODEL_JSON":return model_reply(rows[:1],truncate=True)
            if failure=="MODEL_MARKER":rows[-1]["tex"]+="[[LW9999]]"
            if failure=="MODEL_ORDER":rows.reverse()
        return model_reply(rows)
    def client():
        return TestClient(create_app(Settings(tmp_path,doi_enabled=False),desktop=True,
            model_transport=httpx.MockTransport(reply),model_connections=MockCatalog()))
    with client() as c:
        path=tex_path(c)
        c.post(path).raise_for_status()
        apply(c,path,"start")
        state=wait(c,path)
        assert state["error"]["code"]==failure and len(calls)==1
        assert state["unknown_count"]==int(failure in {"MODEL_NETWORK","MODEL_TIMEOUT"})
        saved={i["id"] for i in state["items"] if i["tex"]}
        if failure in {"MODEL_JSON","MODEL_MARKER"}:assert saved
        q=c.post(path+"/quote",json={"action":"sample"}).json()
        assert q["batches"] and saved.isdisjoint(q["ids"])
    with client() as c:
        assert c.get(path).is_success and len(calls)==1
        body=dict(action="sample",ids=q["ids"],binding=state["translation"],generation=state["generation"],quote=q["quote"])
        apply(c,path,"budget",input_rate=1,output_rate=2)
        assert c.patch(path,json=body).status_code==409
        body["quote"]=c.post(path+"/quote",json=body).json()["quote"]
        with ThreadPoolExecutor(2) as pool:
            assert sorted(pool.map(lambda _: c.patch(path,json=body).status_code,range(2)))==[200,409]
        state=wait(c,path)
        assert len(calls)==2 and calls[-1]==body["ids"] and saved.isdisjoint(calls[-1])
        with db.connect(tmp_path) as con:
            task=tasks.task_row(con,state["paper_id"])
            assert tasks.quotation(con,tmp_path,task,tasks.Command(action="fill"),MockCatalog())["quote"]!=tasks.quotation(
                con,tmp_path/"other",task,tasks.Command(action="fill"),MockCatalog())["quote"]


def test_protected_sentence_split():
    markers=["[[LW0123]] ⟪a + b⟫","(Smith et al., 2019)","[2, 3]","$x + y$"]
    item=dict(id="a",kind="body",source="One simple sentence. "*31+" ".join(markers)+" Last sentence. "*50)
    parts=plan.split_paragraph(item,115)
    for token in markers:
        assert sum(token in part["prompt_source"] for part in parts)==1
    assert parts[0]["prompt_source"].endswith(".")
    with pytest.raises(ValueError):
        plan.check_content(item,"译文"+item["source"])
