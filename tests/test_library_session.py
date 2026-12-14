from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app import desktop_server, db
from test_tex_model_connections import MemoryProfile
from test_workspace import insert_papers

HEADER = "X-Library-Session"
RS = "/api/v1/research"
OPEN = "/desktop/api/library"
ARCHIVE = "/api/v1/papers/1/archive"
ORIGIN = "http://127.0.0.1"


@pytest.fixture
def desk(tmp_path, monkeypatch):
    monkeypatch.setattr(desktop_server, "DesktopProfile", MemoryProfile)
    with TestClient(desktop_server.desktop_app(tmp_path, "test"), base_url=ORIGIN,
                    headers={"Origin": ORIGIN}) as client:
        client.get("/desktop/connect?session=test").raise_for_status()
        client.post(OPEN, json=dict(path=str(tmp_path/"A"), create=True)).raise_for_status()
        insert_papers(tmp_path/"A", 1)
        yield client


def test_stale_write_even_after_return(desk, tmp_path):
    first = desk.get(RS).json()["session"]
    desk.headers[HEADER] = first
    pending = desk.build_request("PATCH", ARCHIVE, json={"archived": True})
    desk.post(OPEN, json=dict(path=str(tmp_path/"B"), create=True)).raise_for_status()
    insert_papers(tmp_path/"B", 1)
    with db.connect(tmp_path/"B") as conn:
        conn.execute("UPDATE papers SET title='Other paper',sha256=?", ("d"*64,))
    assert desk.send(pending).status_code == 409
    assert desk.post(OPEN, json=dict(path=str(tmp_path/"A"))).status_code == 409
    desk.headers[HEADER] = desk.get(RS).json()["session"]
    desk.post(OPEN, json=dict(path=str(tmp_path/"A"))).raise_for_status()
    assert desk.send(pending).status_code == 409
    for name in "AB":
        with db.connect(tmp_path/name) as conn:
            assert conn.execute("SELECT archived_at FROM papers WHERE id=1").fetchone()[0] is None


def test_missing_and_valid(desk):
    assert desk.patch(ARCHIVE, json={"archived": True}).status_code == 409
    key = desk.get(RS).json()["session"]
    for page in ("/desktop", "/papers"):
        assert f'name="library-session" content="{key}"' in desk.get(page).text
    desk.headers[HEADER] = key
    desk.patch(ARCHIVE, json={"archived": True}).raise_for_status()


@pytest.mark.parametrize("mode", ["backup", "failed", "connection"])
def test_reopen(desk, tmp_path, mode):
    old = desk.get(RS).json()["session"]
    desk.headers[HEADER] = old
    if mode == "connection":
        response = desk.post("/desktop/api/connections", json=dict(name="mock", base_url="https://mock.test/v1",
                             models=["fixture"], key="fixture", make_default=True))
    else:
        with patch.object(desktop_server.desktop_backup, "create",
                          wraps=desktop_server.desktop_backup.create, side_effect=OSError if mode=="failed" else None):
            response = desk.post("/desktop/api/backup", json=dict(path=str(tmp_path/"test.zip")))
    assert response.status_code == {"failed":503, "backup":200, "connection":201}[mode]
    state = desk.get(RS).json()
    assert old != state["session"] == response.headers.get(HEADER)
    body = dict(action="layout", session=state["session"], version=state["version"], layout={"hidden":False})
    assert desk.post(RS, json=body).status_code == 409
    desk.headers[HEADER] = state["session"]
    desk.post(RS, json=body).raise_for_status()


def test_tex_quote_cannot_cross_reopen(desk, tmp_path):
    from test_tex_tasks import tex_path
    desk.headers[HEADER] = desk.get(RS).json()["session"]
    path = tex_path(desk)
    desk.post(path).raise_for_status()
    old = desk.post(path+"/quote", json={"action":"start"}).json()["quote"]
    result = desk.post("/desktop/api/backup", json={"path":str(tmp_path/"b.zip")})
    desk.headers[HEADER] = result.headers[HEADER]
    current = desk.post(path+"/quote", json={"action":"start"}).json()["quote"]
    assert old != current
    assert desk.patch(path, json=dict(action="start", quote=old)).status_code == 409
    assert desk.get(path).json()["requests"] == []
