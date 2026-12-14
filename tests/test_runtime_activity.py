"""Regressions for library shutdown, unbounded activity and writer contention."""
import asyncio
import threading
import time
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient

from app import db, desktop_server, imports, research_review, tex_worker
from app.main import instance_lock
from test_tex_model_connections import MemoryProfile


@contextmanager
def desktop(tmp_path, monkeypatch):
    profile = MemoryProfile(tmp_path)
    root = tmp_path / "fixture"
    db.initialize(root)
    profile.update(library=str(root))
    monkeypatch.setattr(desktop_server, "DesktopProfile", lambda _: profile)
    app = desktop_server.desktop_app(tmp_path, "fixture")
    with TestClient(app, base_url="http://127.0.0.1") as client:
        client.get("/desktop/connect?session=fixture").raise_for_status()
        yield root, client


@pytest.mark.parametrize("history", [20, 200])
def test_research_activity_survives_history_limit(tmp_path, monkeypatch, history):
    with desktop(tmp_path, monkeypatch) as (root, client):
        with db.connect(root) as conn:
            conn.executemany("""INSERT INTO research_runs(kind,status,total,binding,version)
                VALUES('local',?,1,'fixture',0)""",
                [(state,) for state in ["running", "queued", "paused", "failed"] + ["succeeded"] * history])
        for all_records in (False, True):
            groups = client.get("/desktop/api/tasks", params={"history": all_records}).json()["groups"]
            for name in ("running", "waiting", "paused", "attention"):
                assert [row["source"] for row in groups[name]] == ["research"]
            assert groups["running"][0]["actions"] == ["open", "revoke"]
            assert len(groups["recent"]) == (history if all_records else 20)
        status = client.get("/desktop/api/status").json()
        assert status["task_counts"] == dict(running=1, waiting=1, paused=1, attention=1)
        assert status["exit_blocked"] is True
        for view in ("library", "activity"):
            compact = client.get("/desktop/api/status", params={"view": view}).json()
            assert compact == {key: status[key] for key in compact}
            assert {"library", "exit_blocked", "task_counts"} <= compact.keys()
            assert "model_connections" not in compact
            if view == "activity":
                assert set(compact) == {"library", "exit_blocked", "task_counts"}
            else:
                assert {"active","interrupted","held","agents","tex_tasks","research_revision"} <= compact.keys()


@pytest.mark.parametrize("worker", ["research", "import", "tex"])
def test_shutdown_drains_local_writer_under_instance_lock(tmp_path, monkeypatch, worker):
    started, release = threading.Event(), threading.Event()

    def blocked(*args):
        started.set()
        assert release.wait(10)

    async def exercise():
        runtime = desktop_server.Runtime(MemoryProfile(tmp_path))
        root = tmp_path / "A"
        await runtime.open(root)
        try:
            assert await asyncio.to_thread(started.wait, 7)
            closing = asyncio.create_task(runtime.stop())
            await asyncio.sleep(.3)
            with pytest.raises(RuntimeError), instance_lock(root):
                pass
        finally:
            release.set()
            if runtime.app:
                await runtime.stop()
            else:
                await closing
        with instance_lock(root):
            pass

    if worker == "research":
        monkeypatch.setattr(research_review, "tick", blocked)
    elif worker == "import":
        monkeypatch.setattr(imports.ImportWorker, "process", blocked)
        monkeypatch.setattr(imports.ImportWorker, "claim", lambda self: {"job_id": 1})
    else:
        async def local_file_processing(self):
            await tex_worker.local_operation(blocked)

        monkeypatch.setattr(tex_worker.TexWorker, "loop", local_file_processing)
    asyncio.run(exercise())


def measure_contention(root, client):
    held = threading.Event()

    def writer():
        with db.connect(root) as conn:
            conn.execute("BEGIN IMMEDIATE")
            held.set()
            time.sleep(1.5)

    other = threading.Thread(target=writer)
    other.start()
    try:
        assert held.wait(8)
        time.sleep(.5)
        start = time.perf_counter()
        client.get("/desktop/api/status").raise_for_status()
        return round((time.perf_counter() - start) * 1000, 1)
    finally:
        other.join()


def test_busy_writer_keeps_status_responsive(tmp_path, monkeypatch):
    with desktop(tmp_path, monkeypatch) as (root, client):
        assert measure_contention(root, client) < 300
