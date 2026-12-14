import asyncio
import json
from threading import Event

import httpx
import pytest
from fastapi.testclient import TestClient

from app import chinese_pdfs
from app.db import connect
from app.main import API, create_app
from test_chinese_pdf import get_agent, paper_fixture, start_full_translation
from test_m3 import import_pdf, reply, settings_for_model, wait_for, wire


class GatedModel:
    def __init__(self):
        self.entered = Event()
        self.release = Event()
        self.paragraphs = []

    async def __call__(self, request):
        source = json.loads(json.loads(request.content)["messages"][-1]["content"])
        if "masked_text" in source:
            self.paragraphs.append(source["unit_id"])
            if not self.release.is_set():
                self.entered.set()
                await asyncio.to_thread(self.release.wait, 10)
        if set(source) == {"title", "author_keywords"}:
            result = {"title_zh": "本地文献翻译" if source["title"] else None,
                      "author_keywords_zh": ["排版"] * len(source["author_keywords"])}
        else:
            result = reply(source)
        return httpx.Response(200, json=wire(result))


def task_state(client, task_path, expected):
    task = get_agent(client, task_path) if isinstance(task_path, int) else client.get(task_path).json()
    if task and task.get("state", task.get("status")) == expected:
        return task
    return None


def control(client, url, action, expected):
    response = client.post(url + "/control", json={"action": action})
    assert response.status_code == 200, response.text
    assert response.json()["state"] == expected


def test_full_pause_drains_paragraph_and_resumes_same_task_after_restart(tmp_path, monkeypatch):
    source = paper_fixture(tmp_path / "source.pdf")
    root = tmp_path / "library"
    model = GatedModel()

    def launch():
        return TestClient(create_app(settings_for_model(root), httpx.MockTransport(model)))

    with launch() as client:
        paper_id = import_pdf(client, source)
        paper = f"{API}/papers/{paper_id}"
        assert not client.get(API + "/agent-tasks").json()["items"]
        task = start_full_translation(client, paper_id)
        task_url = f"{API}/agent-tasks/{task}"
        try:
            assert model.entered.wait(10)
            assert get_agent(client, task)["stage"] == "body"
            current = client.get(paper + "/body").json()["active_job"]
            assert current["control"] is None
            assert client.post(current["status_url"] + "/control", json={"action": "pause"}).status_code == 409
            control(client, task_url, "pause", "pausing")
        finally:
            model.release.set()
        paused = wait_for(lambda: task_state(client, task, "paused"))
        assert paused["id"] == task
        assert paused["control"]["actions"] == ["resume", "cancel"]
        assert client.get(paper + "/workspace-detail").json()["translation"]["state"] == "paused"
        assert len(model.paragraphs) == len(set(model.paragraphs)) == 1
        completed = model.paragraphs[0]
        assert client.get(paper + "/body").json()["available"] == 1
        assert start_full_translation(client, paper_id) == task
        assert client.get(current["status_url"]).json()["progress"]["completed"] == 1

    with launch() as client:
        assert task_state(client, task, "paused")["id"] == task
        assert model.paragraphs == [completed]
        revision = client.post(paper + f"/body/{completed}/revisions",
                               json={"expected": 0, "text_zh": "手工校订随暂停和续跑保留。"})
        assert revision.status_code == 200, revision.text
        control(client, task_url, "resume", "queued")
        assert wait_for(lambda: task_state(client, task, "succeeded"))["id"] == task
        assert model.paragraphs.count(completed) == 1
        saved = client.get(paper + "/body-document?include_pdf=true").json()["items"]
        assert next(unit for unit in saved if unit["id"] == completed)["translation"]["text_zh"] == "手工校订随暂停和续跑保留。"

        prepare = chinese_pdfs.prepare
        preparing, release = Event(), Event()

        def gated_prepare(*args):
            preparing.set()
            release.wait(10)
            return prepare(*args)

        monkeypatch.setattr(chinese_pdfs, "prepare", gated_prepare)
        replacement = start_full_translation(client, paper_id)
        try:
            assert preparing.wait(10)
            control(client, f"{API}/agent-tasks/{replacement}", "cancel", "cancelling")
        finally:
            release.set()
        assert wait_for(lambda: task_state(client, replacement, "cancelled"))["id"] == replacement
        assert client.get(paper + "/body-document?include_pdf=true").json()["items"] == saved


@pytest.mark.parametrize("full", [False, True], ids=["chapter", "full"])
def test_cancel_drains_paragraph_and_new_task_reuses_finished_text(tmp_path, full):
    source = paper_fixture(tmp_path / "source.pdf")
    root = tmp_path / "library"
    model = GatedModel()
    with TestClient(create_app(settings_for_model(root), httpx.MockTransport(model))) as client:
        paper_id = import_pdf(client, source)
        paper = f"{API}/papers/{paper_id}"
        sections = client.get(paper + "/body").json()["sections"]
        scope = {"scope": "section", "section_id": sections[0]["id"]}
        def start():
            if full:
                return {"task_ids": [start_full_translation(client, paper_id)]}
            response = client.post(paper + "/translation-jobs", json=scope)
            assert response.status_code == 202, response.text
            return response.json()

        job = start()
        job_id = job["task_ids"][0] if full else job["job_id"]
        url = f"{API}/agent-tasks/{job_id}" if full else job["status_url"]
        status_url = job_id if full else url
        try:
            assert model.entered.wait(10)
            paragraph_job = client.get(paper + "/body").json()["active_job"]["status_url"]
            control(client, url, "cancel", "cancelling")
        finally:
            model.release.set()
        stopped = wait_for(lambda: task_state(client, status_url, "cancelled"))
        assert stopped["control"]["actions"] == []
        progress = client.get(paragraph_job).json()["progress"]
        assert progress["completed"] == 1
        assert progress["interrupted"] > 0
        completed = model.paragraphs[0]
        assert model.paragraphs == [completed]
        assert client.post(url + "/control", json={"action": "resume"}).status_code == 409
        assert client.get(paper + "/workspace-detail").json()["translation"]["state"] == "cancelled"
        replacement = start()
        assert replacement != job
        if full:
            wait_for(lambda: task_state(client, replacement["task_ids"][0], "succeeded"))
            assert client.get(paper + "/workspace-detail").json()["translation"]["state"] == "ready"
        else:
            finished = wait_for(lambda: task_state(client, replacement["status_url"], "succeeded"))
            assert finished["progress"]["reused"] == 1
        assert model.paragraphs.count(completed) == 1
        with connect(root) as db:
            assert not db.execute("PRAGMA foreign_key_check").fetchall()
