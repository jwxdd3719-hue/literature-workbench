"""Repeat the RC4 review on temporary synthetic libraries. Print observations as JSON."""
import json
import statistics
import sys
import tempfile
import uuid
import hashlib
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BASE), str(BASE / "tests")]
sys.dont_write_bytecode = True


def offline(event, args):
    local = ("127.0.0.1", "::1", "localhost", None)
    if (event == "socket.connect" and args[1][0] not in local
            or event == "socket.getaddrinfo" and args[0] not in local):
        raise PermissionError("Offline review")


sys.addaudithook(offline)
from app import db, library, research

def benchmark(root):
    # Match the paper/topic cardinalities and data in scripts/check_research_perf.py.
    db.initialize(root)
    with db.connect(root) as conn:
        with patch.object(uuid, "uuid4", side_effect=[uuid.UUID(int=i) for i in range(1, 1011)]):
            research.publish(conn, {}, dict(rows=[dict(path=[f"D{d}", f"T{t}"])
                                              for d in range(10) for t in range(100)]))
        conn.execute("""WITH RECURSIVE seq(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM seq WHERE n<10000)
            INSERT INTO papers(id,original_name,pdf_relpath,sha256,byte_size,page_count,title,authors_json,
            author_keywords_json,field_states_json,parser_version,parse_state,storage_state,created_at,archived_at)
            SELECT n,n,n,printf('%064x',n),100,1,'Fixture '||n,'[]','[]','{}','test','ready','ready',
            '2026-01-01', CASE WHEN n%23=0 THEN '2026-02-01' END FROM seq""")
        topics = [r[0] for r in conn.execute("SELECT id FROM research_nodes WHERE level=1 ORDER BY parent,name")]
        conn.executemany("INSERT INTO research_links VALUES(?,?,1,?,1)",
                         ((n, topics[(n+101*k) % 1000], "related" if k else "core")
                          for n in range(1, 10001) for k in range(5)))
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    try:
        from app.topic_cache import observe_library
    except ModuleNotFoundError:  # RC4 comparison
        return measure(root)
    with observe_library(root):
        return measure(root)


def measure(root):
    statements = []

    @contextmanager
    def trace(path):
        with db.connect(path) as connection:
            connection.set_trace_callback(statements.append)
            yield connection

    result = {}
    for label, kw in [("one", {"limit": 1}), ("page", {}), ("next_page", {"offset": 50}),
                      ("anchor", {"anchor_id": 5000}),
                      ("title_query", {"query": "Fixture 1"})]:
        def fetch():
            return library.list_papers(root, workspace=True, **kw)

        started = time.perf_counter()
        initial = fetch()
        first_ms = round((time.perf_counter() - started) * 1000, 2)
        statements.clear()
        with patch.object(library, "connect", trace):
            expected = fetch()
        assert initial == expected
        checksum = hashlib.sha256(json.dumps(expected, sort_keys=True).encode()).hexdigest()
        reads = [s for s in statements if s.lstrip().upper().startswith(("SELECT ", "WITH "))]
        row = dict(response_sha256=checksum, first_ms=first_ms, matches=expected["total"], rows=len(expected["items"]), reads=len(reads),
                   jobs=sum("FROM jobs j" in s for s in reads),
                   tags=sum("FROM paper_tags pt" in s for s in reads))
        times = []
        for _ in range(30):
            start = time.perf_counter()
            actual = fetch()
            times.append((time.perf_counter() - start) * 1000)
            assert actual == expected
        row["current"] = dict(median_ms=round(statistics.median(times), 2),
                              p95_ms=round(sorted(times)[28], 2))
        row["samples_ms"] = [round(x, 3) for x in times]
        result[label] = row
    return result



if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as scratch:
        print(json.dumps(benchmark(Path(scratch)), indent=2))
