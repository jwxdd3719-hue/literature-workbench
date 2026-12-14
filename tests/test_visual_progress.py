"""Regression checks for lightweight polling and task recovery."""
import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import visual, visual_routes
from app.db import connect
from test_visual import fixture


def test_progress_skips_history_until_finished(tmp_path):
    fixture(tmp_path, 2)
    app = FastAPI()
    visual_routes.mount(app, "/api", tmp_path, None, None, None)
    state = visual.load(tmp_path, 1)
    state.update(running=True, status="等待响应")
    state["rows"][0].update(state="已完成", data={"blocks": ["synthetic"]})
    with connect(tmp_path) as db:
        visual.save(db, state)
        visual.history(db, state, "initial")
    url = "/api/papers/1/visual"
    with TestClient(app) as client:
        progress = client.get(url, params={"progress": True}).json()
        assert progress["rows"][0] == {"page": 1, "state": "已完成"}
        assert "versions" not in progress and "events" not in progress
        assert client.get(url).json()["versions"][0]["label"] == "initial"
        state["running"] = False
        with connect(tmp_path) as db:
            visual.save(db, state)
        assert client.get(url, params={"progress": True}).json() == client.get(url).json()


def test_interrupted_pages_never_resend_unknown():
    state = dict(running=True, sent=1, rows=[
        dict(state="等待发送", before="已完成"), dict(state="等待响应"),
        dict(state="已保存"), dict(state="已发送"),
    ])
    visual.settle_pages(state)
    assert not state["running"] and "sent" not in state
    assert [r["state"] for r in state["rows"]] == ["已完成", "结果未知", "需要处理", "结果未知"]


def test_collect_batch_waits_for_siblings():
    done = []

    async def fail():
        raise ValueError("first")

    async def finish():
        await asyncio.sleep(0)
        done.append(True)

    async def run():
        with pytest.raises(ValueError, match="first"):
            await visual.collect_batch([fail(), finish()])
        assert done

    asyncio.run(run())
