"""Measure isolated PDF subprocess and repeated reads on a generated file."""
import hashlib
import time
import statistics
import os

from fastapi.testclient import TestClient
from app import db, pdf_reading
from app.config import Settings
from app.main import create_app
from test_tex_tasks import paper_content
from test_workspace import insert_papers


def test_pdf_revisit(tmp_path, monkeypatch):
    db.initialize(tmp_path)
    insert_papers(tmp_path, 1)
    data = paper_content()
    (tmp_path/"pdfs/1.pdf").write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    version = "c"*32
    folder = tmp_path/"tex-artifacts"/"1"/version
    folder.mkdir(parents=True)
    file = folder/"translation.pdf"
    file.write_bytes(data)
    with db.connect(tmp_path) as conn:
        conn.execute("UPDATE papers SET sha256=?,byte_size=?", (digest,len(data)))
        conn.execute("""INSERT INTO tex_tasks(paper_id,source_sha256,plan_json,published_version)
                        VALUES(1,?,'{"items":[]}',?)""", (digest,version))
    calls = []
    read = pdf_reading.read

    def counted(*args):
        calls.append(args[2])
        return read(*args)

    monkeypatch.setattr(pdf_reading, "read", counted)
    with TestClient(create_app(Settings(tmp_path,doi_enabled=False),desktop=True)) as client:
        base = "/api/v1/papers/1/reading/"
        client.get(base.rstrip("/")).raise_for_status()
        for suffix in ("original/"+digest+"/text", "published/"+version+"/image", "published/"+version+"/text"):
            times = []
            for i in range(6):
                start = time.perf_counter()
                response = client.get(base+suffix)
                times.append(round((time.perf_counter()-start)*1000,2))
                response.raise_for_status()
                if i == 0:
                    expected = response.content
                assert response.content == expected
            print(suffix.split("/")[0],suffix.split("/")[-1],"cold",times[0],"repeat median",statistics.median(times[1:]))
        assert calls.count("render")==1 and calls.count("text")==2
        stamp = file.stat().st_mtime_ns + 2_000_000_000
        os.utime(file,ns=(stamp,stamp))
        client.get(base+suffix).raise_for_status()
        assert calls.count("text")==3
        file.unlink()
        assert client.get(base+suffix).status_code == 404
