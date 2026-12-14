"""Behavior shared by the quote, layout and research paths."""
from types import SimpleNamespace

import pymupdf
import pytest

from app import db, research, research_review, research_refusals, tex_tasks
from app.errors import RequestError
from app.pdf.translation_layout import table_regions
from test_workspace import insert_papers


def test_pending_is_batched_and_rejections_are_private_to_each_paper(tmp_path):
    db.initialize(tmp_path)
    insert_papers(tmp_path, 100)
    with db.connect(tmp_path) as conn:
        research.publish(conn, {}, {"rows": [{"path": ["Tests", "Paper"]}]})
        tree = research.nodes(conn)
        research_review.analyze(conn, range(1, 101), tree, research_review.version(conn))
        topic = next(key for key, node in tree.items() if node["name"] == "Paper")
        research_refusals.reject(conn, 1, {"node:" + topic: "Paper"})
        queries = []
        conn.set_trace_callback(queries.append)
        results = research_review.pending(conn)
        conn.set_trace_callback(None)
        assert len(queries) <= 3
        by_paper = {row["paper"]: row for row in results}
        assert len(by_paper) == 100
        assert not by_paper[1]["links"]
        assert by_paper[2]["links"][0]["topic"] == topic


@pytest.mark.parametrize("origin", ["manual", "restored", "legacy_edit"])
def test_retry_respects_protected_edits_at_quote_and_submit(origin, monkeypatch):
    items = [{"id": "a"}]
    records = {"a": {"origin": origin}}
    monkeypatch.setattr(tex_tasks, "fragment_rows", lambda *_: records)
    body = tex_tasks.Command(action="retry", ids=["a"])
    for options in ({"records": records}, {"settings": object()}):
        with pytest.raises(RequestError) as error:
            tex_tasks.selection_groups(None, {"id": 1}, body, None, items, items, **options)
        assert error.value.error["code"] == "REVISION_CONFLICT"


@pytest.mark.parametrize("y", [40, 115])
def test_table_rules_on_either_side_of_caption(y):
    caption = [SimpleNamespace(text="Table 1: results", bbox=(10, y, 110, y+10))]
    rules = [dict(rect=pymupdf.Rect(5, top, 115, top+1)) for top in (60, 80, 100)]
    page = SimpleNamespace(get_drawings=lambda: rules)
    assert table_regions(page, [caption]) == [("1", (5, 60, 115, 101), caption)]
