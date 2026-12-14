import asyncio
import json
import os
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.model_client import ModelClient, ModelError, model_capability
from app.research_classification import Answers
from app.tex_planning import ReviewOutput
from test_continuous_analysis import HealthyWorker, enable
from test_research_model import make
from test_tex_model_connections import MemoryProfile
from test_tex_tasks import apply, tex_path, translated, wait


class LoopbackTransport(httpx.AsyncBaseTransport):
    def __init__(self, port):
        self.port = port
        self.transport = httpx.AsyncHTTPTransport(trust_env=False)

    async def handle_async_request(self, request):
        url = request.url.copy_with(scheme="http", host="127.0.0.1", port=self.port)
        local = httpx.Request(request.method, url, content=request.content, extensions=request.extensions)
        return await self.transport.handle_async_request(local)

    async def aclose(self):
        await self.transport.aclose()


@pytest.fixture
def model_server():
    calls, failure = [], []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            data = json.loads(body["messages"][1]["content"])
            calls.append({"path": self.path, **body})
            status = 200
            items = data.get("items") or []
            if failure:
                status = 400
                payload = {"error": {"param": "reasoning_effort"}}
            else:
                if items:
                    result = {"items": [dict(id=i["id"], core=i["candidates"][0]["id"], status="matched",
                                             terms=[], related=[], alternatives=[], proposals=[]) for i in items]}
                else:
                    rows = data.get("segments", [])
                    result = {"segments": [dict(id=i["id"], issues=[]) if "tex" in i else translated(i) for i in rows]}
                payload = {"choices": [{"finish_reason": "stop", "message": {
                    "content": json.dumps(result), "reasoning_content": "synthetic redaction marker"}}],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 25, "total_tokens": 75,
                              "completion_tokens_details": {"reasoning_tokens": 15}}}
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_port, calls, failure
        finally:
            server.shutdown()
            thread.join()


def profile_with_model(path, base="https://api.deepseek.com", name="deepseek-flash"):
    profile = MemoryProfile(path)
    profile.update(base_url=base, model_name=name)
    return profile


def select(catalog, role, effort, confirmed=True):
    current = catalog.effort_choices()[role]["selection"]
    catalog.select_effort(role, catalog.role_choices()[role], current, effort, confirmed)


def test_http_role_snapshots_authorization_and_usage(tmp_path, model_server):
    port, calls, _ = model_server
    research_root = tmp_path / "research"
    profile = profile_with_model(tmp_path)
    catalog = profile.connections
    gateway, _, _ = make(research_root)
    gateway.catalog = catalog
    rate = next(iter(gateway.rates.values()))
    gateway.rates = {("legacy-default", 1, "deepseek-flash"): rate}
    gateway.client = ModelClient(profile.settings(research_root), LoopbackTransport(port))
    gateway.auto.worker = HealthyWorker()
    enable(gateway)
    select(catalog, "translation", "none")
    assert gateway.auto.status("fixture-session")["state"] == "on"
    stale = gateway.preview("manual", [1], rate.maximum)
    with pytest.raises(ValueError, match="暂停自动分析"):
        select(catalog, "primary", "high", confirmed=False)
    select(catalog, "primary", "high")
    assert gateway.auto.status("fixture-session")["state"] == "paused"
    from app.errors import RequestError
    with pytest.raises(RequestError):
        gateway.confirm("manual", stale["token"])
    fixed = gateway.preview("manual", [1], rate.maximum)
    run = gateway.confirm("manual", fixed["token"])
    select(catalog, "primary", "max")
    async def execute():
        try:
            await gateway.step(run)
        finally:
            await gateway.client.close()
    asyncio.run(execute())
    assert calls[0]["reasoning_effort"] == "high"
    assert calls[0]["thinking"] == {"type": "enabled"}
    assert calls[0]["max_tokens"] == rate.output_tokens
    assert calls[0]["response_format"]["type"] == "json_object"
    assert gateway.preview("manual", [1], rate.maximum)["reuse"] == [1]
    assert gateway.billing_view()["ledger"]["calls"][0]["usage"][0]["reasoning_tokens"] == 15
    enable(gateway)
    assert gateway.auto.status("fixture-session")["state"] == "on"

    root = tmp_path / "translation"
    with TestClient(create_app(Settings(root, doi_enabled=False), desktop=True, model_connections=catalog,
                               model_transport=LoopbackTransport(port))) as client:
        path = tex_path(client)
        client.post(path).raise_for_status()
        quote = client.post(path + "/quote", json={"action": "start"}).json()
        assert quote["reasoning"][0]["parameters"] == {"thinking": {"type": "disabled"}}
        apply(client, path, "start", quote=quote["quote"])
        state = wait(client, path)
        assert state["requests"][0]["reasoning_tokens"] == 15
        usage = state["usage"]["translation"]["api"]
        assert usage["output_tokens"] == 25 * usage["requests"]
        assert usage["reasoning_tokens"] == 15 * usage["requests"]
        assert "redaction marker" not in json.dumps(state)
        translation_calls = calls[1:]
        assert translation_calls and all(body["thinking"] == {"type": "disabled"} for body in translation_calls)
        assert not any("reasoning_effort" in body for body in translation_calls)
        ids = [row["id"] for row in state["items"] if row.get("tex")][:1]
        assert ids
        select(catalog, "translation", "low")
        review = client.post(path + "/quote", json={"action": "review", "ids": ids, "deep": True}).json()
        apply(client, path, "review", quote=review["quote"], ids=ids, deep=True)
        wait(client, path)
        assert calls[-1]["reasoning_effort"] == "low"
    if evidence := os.environ.get("WORKBENCH_TEST_REQUEST_EVIDENCE"):
        Path(evidence).write_text(json.dumps(calls, ensure_ascii=False, indent=2), encoding="utf-8")


@pytest.mark.parametrize("model,enabled", [
    ("gpt-6-luna", True), ("gpt-6.1-terra", True), ("gpt-6.2-sol", False),
    ("gpt-6.2-astra", False), ("gpt-6.3-astra", False),
])
def test_openai_http_and_rejection(tmp_path, model_server, model, enabled):
    port, calls, failure = model_server
    profile = profile_with_model(tmp_path, "https://api.openai.com", model)
    catalog = profile.connections
    assert model_capability("https://api.openai.com", model)["can_disable"] is enabled
    assert model_capability("http://127.0.0.1/v1", model)["efforts"] == ()
    if not enabled:
        with pytest.raises(ValueError, match="不支持"):
            select(catalog, "primary", "none")
    select(catalog, "primary", "xhigh")
    settings = profile.settings(tmp_path)
    async def execute():
        client = ModelClient(settings, LoopbackTransport(port))
        try:
            failure.append(True)
            with pytest.raises(ModelError, match="MODEL_REASONING"):
                await client.complete("Reply in JSON", {"items": []}, Answers, max_output_tokens=2048)
        finally:
            await client.close()
    asyncio.run(execute())
    assert len(calls) == 1
    request, = calls
    assert request["path"] == "/v1/chat/completions"
    assert request["reasoning_effort"] == "xhigh"
    assert request["max_completion_tokens"] == 2048
    assert request["response_format"]["json_schema"]["strict"] is True
    assert "thinking" not in request


def test_each_documented_effort_matches_http_request(tmp_path, model_server):
    port, calls, _ = model_server
    openai = "https://api.openai.com/v1"
    deepseek = "https://api.deepseek.com/v1"
    initial = Settings(tmp_path, model_base_url=openai, model_name="gpt-6-luna", model_api_key="fixture-only")
    levels = ("low", "medium", "high", "xhigh", "max")
    cases = []
    for model in ("gpt-6-luna", "gpt-6.1-terra", "gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.3-astra"):
        option = ("none", *levels) if model in ("gpt-6-luna", "gpt-6.1-terra") else levels
        cases.append((openai, model, None, Answers, {"reasoning_effort": "none" if "none" in option else "low"}))
        cases.extend((openai, model, effort, Answers, {"reasoning_effort": effort}) for effort in option)
    for model in ("deepseek-flash", "deepseek-v4-pro", "deepseek-v4-flash", "deepseek-v4-flash-vision-exp"):
        cases.append((deepseek, model, "none", ReviewOutput, {"thinking": {"type": "disabled"}}))
        cases.extend((deepseek, model, effort, ReviewOutput, {"thinking": {"type": "enabled"}, "reasoning_effort": effort})
                     for effort in ("low", "high", "max"))
    cases.extend([
        (deepseek, "deepseek-flash", None, ReviewOutput, {"thinking": {"type": "disabled"}}),
        (deepseek, "deepseek-flash", None, Answers, {}),
        ("http://localhost/v1", "gpt-6-luna", None, Answers, {}),
    ])

    async def execute():
        client = ModelClient(initial, LoopbackTransport(port))
        try:
            for endpoint, model, effort, output, expected in cases:
                fixed = replace(initial, model_base_url=endpoint, model_name=model, model_reasoning_effort=effort)
                await client.complete("Synthetic JSON fixture", {}, output, settings=fixed, max_output_tokens=2048)
                received = calls[-1]
                assert received["model"] == model
                assert {key: received[key] for key in ("thinking", "reasoning_effort") if key in received} == expected
                if endpoint == openai:
                    assert received["max_completion_tokens"] == 2048
                    assert received["response_format"]["type"] == "json_schema"
                elif endpoint == deepseek:
                    assert received["max_tokens"] == 2048
                    assert received["response_format"]["type"] == "json_object"
                else:
                    assert received["max_tokens"] == 2048
                    assert "response_format" not in received
        finally:
            await client.close()

    asyncio.run(execute())
    assert len(calls) == len(cases)
    if evidence := os.environ.get("WORKBENCH_TEST_WIRE_MATRIX"):
        fields = ("path", "model", "thinking", "reasoning_effort", "max_tokens", "max_completion_tokens", "response_format")
        output = [{"endpoint": endpoint, "selection": effort or "legacy",
                   **{field: (body[field]["type"] if field == "response_format" else body[field])
                      for field in fields if field in body}}
                  for (endpoint, _, effort, _, _), body in zip(cases, calls, strict=True)]
        Path(evidence).write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
