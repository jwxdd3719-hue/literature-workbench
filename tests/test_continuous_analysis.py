import asyncio
import io
import time

import pytest

from app import db
from app.imports import ImportWorker, accept_upload
from app.desktop_profile import DesktopProfile, PROFILE_FOLDER
from app.research_review import tick
from test_research_model import make


class HealthyWorker:
    def done(self):
        return False


def enable(gateway):
    state = gateway.auto.status("fixture-session")
    assert state["can_enable"], state
    gateway.auto.enable("fixture-session",state["confirmation"])


def publication(gateway, number, *, batch=None):
    if batch is None:
        class Upload:
            filename = "fixture.pdf"
            size = None
            file = io.BytesIO(f"%PDF-1.7 fixture {number}".encode())
        batch = accept_upload(gateway.root,[Upload()],10_000,None)
    with db.connect(gateway.root) as con:
        row = con.execute("""SELECT f.*,j.id AS job_id FROM import_files f JOIN jobs j
                           ON j.import_file_id=f.id WHERE f.batch_id=?""",(batch,)).fetchone()
        con.execute("UPDATE papers SET storage_state='staging' WHERE id=?",(number,))
        ImportWorker(gateway.settings,translate_abstract=False).publish(con,row,number)
    return batch


def next_run(gateway):
    tick(gateway.root,gateway)
    gateway.auto.dispatch()
    with db.connect(gateway.root) as con:
        pending = con.execute("SELECT id FROM research_runs WHERE status='queued' AND grant_token IS NOT NULL").fetchone()
    if pending:
        asyncio.run(gateway.step(pending[0]))
        return pending[0]


def test_continuous_analysis_lifecycle(tmp_path):
    gateway,calls,flags = make(tmp_path,count=8)
    base_binding = gateway.catalog.binding
    gateway.auto.worker = HealthyWorker()
    gateway.catalog.binding = None
    assert "未配置主模型" in gateway.auto.status("s")["error"]
    gateway.catalog.binding = base_binding
    rates,gateway.rates = gateway.rates,{}
    assert "尚未配置费率" in gateway.auto.status("s")["error"]
    gateway.rates = rates
    assert gateway.auto.status("s")["authorization"] == "未授权"
    batch = publication(gateway,2)
    for _ in range(3):
        enable(gateway)
        gateway.revoke_grant()
        assert gateway.auto.status("s")["state"] == "off"
    enable(gateway)
    publication(gateway,2,batch=batch)
    assert next_run(gateway) is None
    other,_,_ = make(tmp_path/"second")
    other.auto.worker = HealthyWorker()
    assert other.auto.status("s")["state"] == "off"
    gateway.recover()
    assert gateway.auto.status("s")["state"] == "on"
    publication(gateway,3)
    next_run(gateway)
    assert len(calls) == 1
    assert gateway.preview("s",[3],100_000)["reuse"] == [3]
    with db.connect(tmp_path) as con:
        assert not con.execute("SELECT 1 FROM research_links").fetchone()
        assert con.execute("SELECT 1 FROM research_suggestions WHERE paper=3 AND origin='model'").fetchone()
    gateway.set_budget("CNY",20_000,1)
    assert gateway.auto.status("s")["state"] == "paused"
    assert "额度不足" in gateway.auto.status("s")["error"]
    publication(gateway,4)
    assert not next_run(gateway)
    gateway.set_budget("CNY",100_000,10)
    next_run(gateway)
    assert len(calls) == 2
    flags.append("timeout")
    publication(gateway,5)
    next_run(gateway)
    assert len(calls) == 3
    assert "超时" in gateway.auto.status("s")["error"]
    publication(gateway,6)
    gateway.recover()
    assert not next_run(gateway)
    flags.clear()
    enable(gateway)
    next_run(gateway)
    assert len(calls) == 4
    assert not next_run(gateway)
    assert gateway.preview("s",[5],100_000)["requests"] == 0
    with db.connect(tmp_path) as con:
        con.execute("UPDATE research_grants SET expires=?",(int(time.time())-1,))
    assert gateway.auto.status("s")["authorization"] == "已到期"
    enable(gateway)
    assert gateway.auto.status("s")["state"] == "on"


def test_continuous_manual_overlap_is_serialized(tmp_path):
    gateway,calls,_ = make(tmp_path,count=4)
    gateway.auto.worker = HealthyWorker()
    enable(gateway)
    publication(gateway,1)
    manual = gateway.preview("human",[1],100_000)
    tick(tmp_path,gateway)
    gateway.auto.dispatch()
    from app.errors import RequestError
    with pytest.raises(RequestError):
        gateway.confirm("human",manual["token"])
    next_run(gateway)
    assert len(calls) == 1


def test_old_model_profile_reuse_keeps_bindings_and_credentials(tmp_path,monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA",str(tmp_path))
    keys = {}
    monkeypatch.setattr(DesktopProfile,"key",lambda self,target=None: keys.get(target or self.target,""))
    monkeypatch.setattr(DesktopProfile,"store_key",lambda self,value,target=None: keys.update({target or self.target:value}))
    older_path = tmp_path / "LiteratureWorkbench"
    newer_path = tmp_path / PROFILE_FOLDER
    older_path.mkdir()
    newer_path.mkdir()
    older = DesktopProfile(older_path)
    older.update(base_url="https://first.invalid/v1",model_name="legacy-model",library="legacy-library")
    older.store_key("fixture-primary")
    translator = older.connections.save(None,name="Fixture translation",base_url="https://second.invalid/v1",
                                       models=["translation-fixture"],key="fixture-translator")
    from app.model_connections import ModelBinding
    older.connections.select_role("translation",ModelBinding(connection_id=translator,version=1,model="translation-fixture"))
    current = DesktopProfile(newer_path)
    current.update(library="current-library")
    assert current.can_import_models()
    current.import_models()
    restored = DesktopProfile(newer_path)
    assert restored.data["library"] == "current-library"
    assert restored.settings(tmp_path).model_name == "legacy-model"
    assert restored.connections.bindings()[0].model == "translation-fixture"
    assert restored.connections.bindings()[1].model == "translation-fixture"
    assert all(item["has_key"] for item in restored.connections.options())
    assert all(item["has_key"] for item in older.connections.options())
    assert "fixture-primary" not in restored.file.read_text(encoding="utf-8")
    assert "fixture-translator" not in restored.file.read_text(encoding="utf-8")
    assert not restored.can_import_models()
