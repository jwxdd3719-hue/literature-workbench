from dataclasses import replace
import json

import httpx
from fastapi.testclient import TestClient

from app import db, tex_tasks
from app.config import Settings
from app.main import create_app
from app.model_client import deepseek_flash
from app.model_connections import ModelBinding
from test_tex_tasks import MockCatalog, apply, model_reply, tex_path, translated, wait


def test_deepseek_truncation_and_missing_only_repair(tmp_path):
    settings = Settings(tmp_path, doi_enabled=False)
    binding = ModelBinding(connection_id="local", version=1, model="deepseek-flash")

    class Catalog(MockCatalog):
        def resolve(self, choice, base):
            return replace(base, model_base_url="https://api.deepseek.com/v1", model_name=choice.model,
                           model_api_key="mock")

    assert not deepseek_flash(replace(settings, model_base_url="https://api.deepseek.com.example",
                                      model_name=binding.model))
    assert not deepseek_flash(replace(settings, model_base_url="https://api.deepseek.com",
                                      model_name="other"))
    mode = ["partial"]
    calls = []

    def response(request):
        body = json.loads(request.content)
        segments = json.loads(body["messages"][1]["content"])["segments"]
        assert body["thinking"] == {"type": "disabled"}
        assert 2048 <= body["max_tokens"] <= 8192
        review = "tex" in segments[0]
        calls.append((review, [s["id"] for s in segments]))
        if review:
            return model_reply([{"id": s["id"], "issues": []} for s in segments])
        rows = [translated(s) for s in segments]
        if mode[0] in ("partial", "cut") and len(rows) > 1:
            mode[0] = "next"
            return model_reply(rows[:1], "length", truncate=True)
        return model_reply(rows)

    with TestClient(create_app(settings, model_transport=httpx.MockTransport(response), desktop=True,
                               model_connections=Catalog())) as client:
        path = tex_path(client)
        client.post(path).raise_for_status()
        apply(client, path, "start", translation=binding.model_dump(), review=binding.model_dump())
        first = wait(client, path)
        assert any(row["finish_reason"] == "length" for row in first["requests"])
        present = [i for i in first["items"] if i["translate"] and i["tex"]]
        missing = [i["id"] for i in first["items"] if i["translate"] and not i["revision"]]
        assert missing and present
        item = present[0]
        apply(client, path, "review", ids=[item["id"]], deep=True)
        first = wait(client, path)
        assert any(review for review, _ in calls)
        apply(client, path, "edit", ids=[item["id"]], revision=item["revision"], tex="人工校订")
        calls.clear()
        command = dict(action="fill", generation=first["generation"], ids=missing, binding=first["translation"])
        for invalid in ({"generation":0}, {"ids": missing + [item["id"]]},
                        {"binding":dict(binding.model_dump(),model="changed")}):
            assert client.patch(path, json=command | invalid).status_code == 409
        assert not calls
        client.patch(path, json=command).raise_for_status()
        assert client.patch(path, json=command).status_code == 409
        repaired = wait(client, path)
        assert [key for review, group in calls for key in group] == missing
        assert all(i["tex"] for i in repaired["items"] if i["translate"])
        assert repaired["requests"][-1]["phase"] == "retry"
        assert next(i["tex"] for i in repaired["items"] if i["id"] == item["id"]) == "人工校订"
        assert repaired["artifacts"]["draft"]
        mode[0] = "cut"
        root = path[:-4]
        before = client.get(root + "/reading").json()
        client.post(root + "/translation", json=dict(action="regenerate", generation=before["generation"],
                    fingerprint=before["files"]["original"]["version"])).raise_for_status()
        failed = wait(client, path)
        assert failed["error"]["code"] == "MODEL_LENGTH"
        assert "截断" in failed["error"]["message"]
        assert client.get(root + "/reading").json()["files"]["draft"]["version"] == before["files"]["draft"]["version"]
        with db.connect(tmp_path) as con:
            assert con.execute("select 1 from retranslation_items").fetchone()
            assert con.execute("select 1 from tex_operations where state='queued'").fetchone()
            staged = {r[0] for r in con.execute("select item_id from retranslation_items where tex is not null")}
        assert staged
        calls.clear()
        apply(client,path,"resume")
        done=wait(client,path)
        assert not done["regenerating"]
        assert staged.isdisjoint(k for _,ids in calls for k in ids)
