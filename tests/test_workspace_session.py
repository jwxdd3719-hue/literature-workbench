from fastapi.testclient import TestClient

from app.desktop_server import desktop_app
from app.db import connect
from test_workspace import insert_papers


def test_session_is_bound_to_library_and_source(tmp_path):
    origin = "http://127.0.0.1"
    headers = {"Origin": origin}
    endpoint = "/desktop/api/workspace-session"
    first, second = tmp_path / "first", tmp_path / "second"
    profile = tmp_path / "profile"
    with TestClient(desktop_app(profile, "fixture"), base_url=origin) as client:
        assert client.get(endpoint).status_code == 403
        client.get("/desktop/connect?session=fixture")

        def activate(path, create):
            result = client.post("/desktop/api/library", headers=headers,
                                 json={"path": str(path), "create": create})
            assert result.status_code == 200, result.text
            headers["X-Library-Session"] = client.get("/api/v1/research").json()["session"]
            if create:
                insert_papers(path, 10)

        activate(first, True)
        body = {"library": str(first), "active": "3",
                "tabs": [{"id": i, "mode": "compare", "version": "published", "extra": "never-store"}
                         for i in range(1, 11)]}
        assert client.put(endpoint, json=body).status_code == 403
        assert client.put(endpoint, json=body, headers=headers).is_success
        session = next(profile.glob("workspace-*.json"))
        assert "never-store" not in session.read_text()
        activate(second, True)
        assert not client.get(endpoint).json()["tabs"]
        assert client.put(endpoint, json=body, headers=headers).status_code == 409
        activate(first, False)
        saved = client.get(endpoint).json()
        assert saved["active"] == "3"
        assert [t["id"] for t in saved["tabs"]] == list(range(1, 11))
        assert saved["tabs"][2]["version"] == "published"
        with connect(first) as db:
            db.execute("UPDATE papers SET sha256=? WHERE id=3", ("a" * 64,))
        assert len(client.get(endpoint).json()["tabs"]) == 9
        session.write_text("{")
        assert client.get(endpoint).json() == {"tabs": [], "active": "library"}
