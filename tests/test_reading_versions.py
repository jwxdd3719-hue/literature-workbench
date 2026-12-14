import hashlib

import httpx
from fastapi.testclient import TestClient
from test_tex_tasks import paper_content

from app.config import Settings
from app.db import connect, initialize
from app.imports import persist
from app.main import API, create_app
from app.pdf.document import parse


def test_read_local_without_requests_or_compile(tmp_path):
    initialize(tmp_path)
    source = tmp_path / "pdfs/1.pdf"
    data = paper_content()
    source.write_bytes(data)
    sha = hashlib.sha256(data).hexdigest()
    with connect(tmp_path) as db:
        pid = persist(
            db, {"original_name": "reading.pdf", "sha256": sha, "byte_size": len(data), "id": -1}, parse(source)
        )
        db.execute("UPDATE papers SET storage_state='ready' WHERE id=?", (pid,))
        db.execute(
            "INSERT INTO tex_tasks(paper_id,source_sha256,plan_json) VALUES(?,?,?)", (pid, sha, '{"items":[]}')
        )
    calls = []

    def fail(request):
        calls.append(request)
        return httpx.Response(500)

    root = f"{API}/papers/{pid}"
    settings = Settings(
        tmp_path, doi_enabled=False, model_name="fake", model_api_key="mock", model_base_url="https://mock.example"
    )
    with TestClient(create_app(settings, model_transport=httpx.MockTransport(fail), desktop=True)) as client:

        def versions():
            return client.get(root + "/reading").json()["files"]

        assert set(versions()) == {"original"}
        assert client.get(root + "/tex/draft-pdf").status_code == 404
        pub, draft, bad = "a" * 32, "b" * 32, "c" * 32
        for name in [pub, draft, bad]:
            folder = tmp_path / "tex-artifacts" / "1" / name
            folder.mkdir(parents=True)
            (folder / "translation.pdf").write_bytes(b"broken" if name == bad else data)
        with connect(tmp_path) as db:
            db.execute("UPDATE tex_tasks SET draft_version=?", (draft,))
        assert set(versions()) == {"original", "draft"}
        assert client.get(root + "/tex/draft-pdf").content == data
        with connect(tmp_path) as db:
            db.execute("UPDATE tex_tasks SET published_version=?", (draft,))
        assert set(versions()) == {"original", "published"}
        with connect(tmp_path) as db:
            db.execute(
                """UPDATE tex_tasks SET draft_version=?,published_version=?,readable_version=?,
                          error_code='TEX_COMPILE_FAILED'""",
                (bad, pub, draft),
            )
        assert set(versions()) == {"original", "draft", "published"}
        for i, (kind, doc) in enumerate(versions().items()):
            assert (
                client.put(
                    root + "/reading/" + kind,
                    json={
                        "version": doc["version"],
                        "page": 1,
                        "zoom": 1 + i * 0.25,
                        "scroll": i * 10,
                        "horizontal": 0,
                    },
                ).status_code
                == 200
            )
        assert [r["position"]["zoom"] for r in versions().values()] == [1, 1.25, 1.5]
        url = root + "/reading/draft/" + draft
        assert client.get(url + "/image").content.startswith(b"\x89PNG")
        assert client.get(url + "/search?q=network").json()[0]["page"] == 1
        assert "translation" in str(client.get(url + "/text").json())
        assert client.get(root + "/reading/draft/" + bad + "/image").status_code == 404
        with connect(tmp_path) as db:
            db.execute("UPDATE tex_tasks SET readable_version=?", (bad,))
            assert not db.execute("SELECT 1 FROM tex_operations").fetchone()
        assert set(versions()) == {"original", "published"}
        assert not calls
