import json
import httpx
from fastapi.testclient import TestClient
from app import db, desktop_server
from app.desktop_profile import DesktopProfile
from app.main import create_app
from app.config import Settings
from app.model_connections import ModelBinding
from test_tex_model_connections import MemoryProfile
from test_tex_tasks import tex_path, apply, wait, model_reply, translated


def extra(profile):
    identifier = profile.connections.save(None, name="Secondary", base_url="https://second.test/v1",
                                          models=["other"], key="fixture-key")
    return ModelBinding(connection_id=identifier,version=1,model="other")


def test_persist_roles(tmp_path, monkeypatch):
    monkeypatch.setattr(DesktopProfile, "key", lambda *args: "fixture-key")
    monkeypatch.setattr(DesktopProfile, "store_key", lambda *args: None)
    p = DesktopProfile(tmp_path)
    p.update(base_url="https://first.test", model_name="original")
    other = extra(p)
    p.connections.select_role("primary", other)
    p = DesktopProfile(tmp_path)
    assert p.settings(tmp_path).model_name == "other"
    assert p.connections.bindings()[0].model == "original"
    p.connections.select_role("translation", other)
    p = DesktopProfile(tmp_path)
    assert p.connections.bindings() == (other,other)
    assert "fixture-key" not in p.file.read_text("utf8")


def test_roles_api(tmp_path,monkeypatch):
    p = MemoryProfile(tmp_path)
    other = extra(p)
    monkeypatch.setattr(desktop_server,"DesktopProfile",lambda _:p)
    url = "/desktop/api/model-roles"
    origin = "http://127.0.0.1"
    with TestClient(desktop_server.desktop_app(tmp_path,"fixture"),base_url=origin,headers={"Origin":origin}) as c:
        assert c.get(url).status_code == 403
        c.get("/desktop/connect?session=fixture").raise_for_status()
        c.post("/desktop/api/library",json=dict(path=str(tmp_path/"lib"),create=True)).raise_for_status()
        c.headers["X-Library-Session"] = c.get("/api/v1/research").json()["session"]
        old = c.get(url).json()["model_roles"]["primary"]
        payload = dict(role="primary",previous=old,binding=other.model_dump())
        result = c.put(url,json=payload)
        result.raise_for_status()
        assert "fixture-key" not in result.text
        assert c.get("/desktop/api/status").json()["model"]["name"] == "other"
        assert result.json()["model_roles"]["translation"] == old
        assert c.put(url,json=payload).status_code == 409
        p.connections.set_credential(other.connection_id,1,key="",clear=True)
        assert c.put(url,json=payload|dict(role="translation")).status_code == 422


def test_changed_quote_and_running_binding(tmp_path):
    p = MemoryProfile(tmp_path)
    other = extra(p)
    catalog = p.connections
    original = catalog.bindings()[0]
    calls = []
    def reply(r):
        body = json.loads(r.content)
        calls.append(body["model"])
        if len(calls)==1:
            raise httpx.ConnectError("offline")
        if "tex" in json.loads(body["messages"][1]["content"])["segments"][0]:
            return model_reply([dict(id=i["id"],issues=[]) for i in json.loads(body["messages"][1]["content"])["segments"]])
        catalog.select_role("translation",original)
        with db.connect(tmp_path) as con:
            assert json.loads(con.execute("SELECT translation_binding FROM tex_tasks").fetchone()[0]) == other.model_dump()
        return model_reply([translated(i) for i in json.loads(body["messages"][1]["content"])["segments"]])
    with TestClient(create_app(Settings(tmp_path,doi_enabled=False),desktop=True,
            model_transport=httpx.MockTransport(reply),model_connections=catalog)) as c:
        path = tex_path(c)
        c.post(path).raise_for_status()
        apply(c,path,"start")
        state = wait(c,path)
        assert calls == [original.model]
        def preview():
            return c.post(path+"/quote",json=dict(action="sample")).json()
        old = preview()
        catalog.select_role("translation",other)
        current = c.get(path).json()
        assert current["translation"] == current["review"] == other.model_dump()
        body = dict(action="sample",ids=old["ids"],quote=old["quote"],binding=state["translation"],generation=state["generation"])
        assert c.patch(path,json=body).status_code == 409
        with db.connect(tmp_path) as con:
            assert json.loads(con.execute("SELECT translation_binding FROM tex_tasks").fetchone()[0]) == original.model_dump()
        q = preview()
        assert q["models"] == [other.model_dump()]
        c.patch(path,json=body|dict(ids=q["ids"],quote=q["quote"],binding=other.model_dump())).raise_for_status()
        after = wait(c,path)
        assert calls[1:] and set(calls[1:]) == {"other"}
        assert after["translation"] == original.model_dump()
        assert all(i["tex"] for i in after["items"] if i["id"] in q["ids"])
        with db.connect(tmp_path) as con:
            assert [json.loads(row[0])["model"] for row in con.execute("SELECT binding_json FROM tex_usage ORDER BY id")] == calls

        selected = q["ids"][:1]
        for payload in (dict(action="fill"),dict(action="retry",ids=selected),dict(action="review",ids=selected,deep=True)):
            cost = c.post(path+"/quote",json=payload).json()
            assert cost["models"] and all(b == original.model_dump() for b in cost["models"]), payload
        c.patch(path,json=payload|dict(quote=cost["quote"])).raise_for_status()
        wait(c,path)
        assert calls[-1] == original.model
