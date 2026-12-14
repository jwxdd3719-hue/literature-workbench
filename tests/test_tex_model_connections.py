import asyncio
import json
from dataclasses import replace

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel

from app import desktop_backup, desktop_server
from app.config import Settings
from app.db import initialize
from app.model_client import ModelClient, ModelError, ModelUsage
from app.model_connections import ModelBinding, ModelConnections


class MemoryProfile:
    def __init__(self, path):
        self.path = path
        self.target = "test-profile"
        self.data = {"base_url": "https://first.test/v1", "model_name": "model-v1"}
        self.credentials = {self.target: "legacy-fixture-key"}
        self.connections = ModelConnections(self)

    def key(self, target):
        return self.credentials.get(target, "")

    def store_key(self, key, target):
        if key:
            self.credentials[target] = key
        else:
            self.credentials.pop(target, None)

    def update(self, **fields):
        self.data = self.data | fields

    def settings(self, path):
        return self.connections.default_settings(Settings(path))


def test_legacy_default_endpoint_versions_rotation_and_deletion(tmp_path):
    profile = MemoryProfile(tmp_path)
    catalog = profile.connections
    settings = Settings(tmp_path)
    original, original_review = catalog.bindings()
    assert original == original_review == ModelBinding(connection_id="legacy-default", version=1, model="model-v1")
    assert catalog.resolve(original, settings).model_api_key == "legacy-fixture-key"

    catalog.save(original.connection_id, name="旧默认", base_url="https://first.test/v1/",
                 models=["model-v1", "alternative"], key="rotated-fixture-key")
    assert catalog.resolve(original, settings).model_api_key == "rotated-fixture-key"
    assert catalog.options()[0]["version"] == 1

    catalog.save(original.connection_id, name="旧默认", base_url="https://second.test/v1",
                 models=["model-v2"], key="")
    assert catalog.options()[0]["version"] == 2
    assert not catalog.options()[0]["has_key"]
    assert catalog.resolve(original, settings).model_base_url == "https://first.test/v1"
    with pytest.raises(ModelError) as missing:
        catalog.bindings()
    assert missing.value.code == "MODEL_REBIND_REQUIRED"

    catalog.save(original.connection_id, name="旧默认", base_url="https://second.test/v1",
                 models=["model-v2"], key="second-fixture-key")
    catalog.set_credential(original.connection_id, 1, key="historical-rotation-fixture-key", clear=False)
    assert catalog.resolve(original, settings).model_api_key == "historical-rotation-fixture-key"
    assert catalog.default_settings(settings).model_api_key == "second-fixture-key"
    assert catalog.options(include_history=True)[0]["history"][0]["has_key"]
    review_id = catalog.save(None, name="审查", base_url="https://review.test/v1",
                             models=["review-model"], key="review-fixture-key")
    review = ModelBinding(connection_id=review_id, version=1, model="review-model")
    current, assigned_review = catalog.bindings(review=review)
    assert current.version == 2 and current.model == "model-v2" and assigned_review == review
    assert catalog.resolve(review, settings).model_base_url == "https://review.test/v1"
    assert "fixture-key" not in json.dumps(profile.data)

    catalog.save(review_id, name="审查", base_url="https://review.test/v1", models=["review-model"], key="", clear=True)
    assert not catalog.ready(review, settings)
    catalog.set_credential(original.connection_id, 1, key="", clear=True)
    assert not catalog.ready(original, settings)
    assert catalog.ready(current, settings)
    catalog.remove(original.connection_id)
    assert not catalog.ready(original, settings) and not catalog.ready(current, settings)
    assert catalog.describe(original, settings)["base_url"] == "https://first.test/v1"
    assert "legacy-default" not in {option["connection_id"] for option in catalog.options()}
    assert not profile.credentials


def test_environment_binding_changes_only_when_endpoint_changes(tmp_path):
    initial = Settings(tmp_path, model_base_url="https://stable.test/v1", model_name="test", model_api_key="first")
    binding, _ = ModelConnections(settings=initial).bindings()
    rotated = replace(initial, model_api_key="rotated", model_name="new-default")
    assert ModelConnections(settings=rotated).resolve(binding, rotated).model_name == "test"
    changed = replace(initial, model_base_url="https://different.test/v1")
    assert not ModelConnections(settings=changed).ready(binding, changed)


class MockOutput(BaseModel):
    segments: list[dict]


def test_mock_receipts_estimate_unknown_and_truncation(tmp_path):
    calls = []
    receipts = []

    def simulate(request):
        calls.append((str(request.url), request.headers["Authorization"], json.loads(request.content)))
        choice = {"message": {"content": '{"segments":[{"id":"s1","tex":"翻译"},{"id":"s2","tex":"'},
                  "finish_reason": "length"}
        if len(calls) == 1:
            return httpx.Response(200, json={"choices": [choice], "usage": {
                "prompt_tokens": 24, "completion_tokens": 15, "total_tokens": 39,
            }})
        if len(calls) == 2:
            return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {
                "content": '{"segments":[{"id":"s1","tex":"审查"}]}'}}]})
        if len(calls) == 3:
            raise httpx.ConnectError("mock failure", request=request)
        return httpx.Response(200, json={"choices": [choice]})

    settings = Settings(tmp_path, model_base_url="https://first.test/v1", model_name="translate", model_api_key="one")
    review = replace(settings, model_base_url="https://review.test/v1", model_name="review", model_api_key="two")

    async def exercise():
        model = ModelClient(settings, httpx.MockTransport(simulate))
        try:
            translation = await model.complete("章节", {"source": "first"}, MockOutput,
                                               record_usage=receipts.append, partial_field="segments", max_output_tokens=100)
            assert translation == {"_failure":"MODEL_LENGTH","segments": [{"id": "s1", "tex": "翻译"}]}
            await model.complete("审查", {}, MockOutput, settings=review, record_usage=receipts.append)
            with pytest.raises(ModelError) as unavailable:
                await model.complete("审查", {}, MockOutput, settings=review, record_usage=receipts.append)
            assert unavailable.value.code == "MODEL_UNAVAILABLE"
            with pytest.raises(ModelError) as invalid:
                await model.complete("旧正文流程", {}, MockOutput)
            assert invalid.value.code == "MODEL_OUTPUT_INVALID"
        finally:
            await model.close()

    asyncio.run(exercise())
    assert receipts[0] == ModelUsage(24, 15, 39, "api", "length",
                                     reasoning_effort="legacy", reasoning_parameters={}, output_limit=100)
    assert receipts[1].source == "estimate"
    assert receipts[1].total_tokens == receipts[1].input_tokens + receipts[1].output_tokens
    assert receipts[2] == ModelUsage(reasoning_effort="legacy", reasoning_parameters={})
    assert calls[0][:2] == ("https://first.test/v1/chat/completions", "Bearer one")
    assert calls[0][2]["max_tokens"] == 100
    assert calls[1][:2] == ("https://review.test/v1/chat/completions", "Bearer two")
    assert calls[1][2]["model"] == "review"


def test_desktop_connections_do_not_return_credentials(tmp_path, monkeypatch):
    monkeypatch.setattr(desktop_server, "DesktopProfile", MemoryProfile)
    host = desktop_server.desktop_app(tmp_path, "session-fixture")
    origin = "http://127.0.0.1"
    with TestClient(host, base_url=origin, headers={"Origin": origin}) as client:
        assert client.get("/desktop/api/connections").status_code == 403
        assert client.get("/desktop/connect?session=session-fixture").status_code == 200
        assert client.post("/desktop/api/library", json={"path": str(tmp_path / "temporary-library"), "create": True}).status_code == 200
        client.headers["X-Library-Session"] = client.get("/api/v1/research").json()["session"]
        response = client.get("/desktop/api/status")
        assert response.json()["model_connections"][0]["has_key"]
        assert response.json()["tex_tasks"] == []
        assert "legacy-fixture-key" not in response.text
        response = client.post("/desktop/api/connections", json={"name": "审查", "base_url": "https://review.test/v1",
                               "models": ["test"], "key": "review-fixture-key"})
        assert response.status_code == 201 and "review-fixture-key" not in response.text
        identifier = response.json()["connection_id"]
        edited = client.put(f"/desktop/api/connections/{identifier}", json={"name": "审查",
                            "base_url": "https://review-v2.test/v1", "models": ["test-v2"], "key": "v2-fixture-key"})
        assert edited.status_code == 200
        rotated = client.put(f"/desktop/api/connections/{identifier}/versions/1/credential", json={"key": "rotated-fixture-key"})
        assert rotated.status_code == 200 and "rotated-fixture-key" not in rotated.text
        invalid = client.post("/desktop/api/connections", json={"key": "overlength" * 300})
        assert invalid.status_code == 422 and "overlength" not in invalid.text
        assert client.delete(f"/desktop/api/connections/{identifier}").status_code == 200
        assert len(client.get("/desktop/api/connections").json()["items"]) == 1


def test_backup_restores_tex_sources_drafts_assets_and_previous_pdf(tmp_path):
    library = tmp_path / "library"
    initialize(library)
    old = library / "tex-artifacts" / "2" / ("a" * 32)
    newest = old.parent / ("b" * 32)
    records = {old / "translation.pdf": b"previous PDF", newest / "main.tex": b"main source",
               newest / "chapters" / "chapter-1.tex": b"chapter source", newest / "assets" / "figure_1.png": b"figure",
               newest / "assets" / "formula_1.pdf": b"vector formula",
               newest / "pdf-review.json": b'{"pdf_sha256":"fixture"}',
               newest / "draft.zip": b"draft source zip", newest / "compile.log": b"compile log",
               newest.parent / "preflight.log": b"preflight log"}
    for path, value in records.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value)
    (newest / "main.aux").write_text("scratch", encoding="utf-8")
    archive = tmp_path / "backup.zip"
    desktop_backup.create(library, archive)
    desktop_backup.restore(archive, tmp_path, "restored")
    for path, value in records.items():
        assert (tmp_path / "restored" / path.relative_to(library)).read_bytes() == value
    assert not (tmp_path / "restored" / (newest / "main.aux").relative_to(library)).exists()
    assert not desktop_backup.safe_member(f"library/tex-artifacts/2/{'a' * 32}/assets/CON.png")
