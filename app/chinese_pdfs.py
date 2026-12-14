"""Prepare source units and locate archived exports from earlier versions."""

import json

from . import library
from .db import connect, dump, fetch_one, scalar
from .pdf import translation_layout

LAYOUT_VERSION = 6


def get_layout(db, paper_id):
    row = fetch_one(db, "SELECT layout_json FROM chinese_pdfs WHERE paper_id=?", (paper_id,))
    return json.loads(row[0]) if row else None


def prepare(root, paper_id):
    paper, source = library.pdf_location(root, paper_id)
    with connect(root) as db:
        if (get_layout(db, paper_id) or {}).get("format") == LAYOUT_VERSION:
            return
        db.execute("BEGIN")
        layout = translation_layout.plan(db, paper, source)
    with connect(root, transaction="immediate") as db:
        if (get_layout(db, paper_id) or {}).get("format") == LAYOUT_VERSION:
            return
        ordinal = scalar(db, "SELECT coalesce(max(ordinal),0) FROM source_units WHERE paper_id=? AND kind='body'",
                             (paper_id,))
        for entry in layout["placements"]:
            if not (unit := entry.pop("unit", None)):
                continue
            entry.pop("extra", None)
            locations = dump(unit["locations"])
            kind = unit.get("kind", "body")
            known = fetch_one(db, """SELECT id FROM source_units WHERE paper_id=? AND pdf_role=? AND original_text=?
                                  AND locations_json=? ORDER BY ordinal LIMIT 1""",
                               (paper_id, unit["pdf_role"], unit["original_text"], locations))
            if known:
                entry["id"] = known["id"]
                continue
            if kind == "body":
                ordinal += 1
            entry["id"] = scalar(db,
                """INSERT INTO source_units(paper_id,section_id,kind,ordinal,original_text,page_from,page_to,
                   parse_state,issue_codes_json,locations_json,protected_spans_json,pdf_role)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?) RETURNING id""",
                (paper_id, unit["section_id"], kind, ordinal if kind == "body" else 1,
                 unit["original_text"], unit["page_from"], unit["page_to"],
                 "needs_review" if unit["issues"] else "ready", dump(unit["issues"]), locations,
                 dump(unit["protected_spans"]), unit["pdf_role"]))
        layout["format"] = LAYOUT_VERSION
        db.execute("""INSERT INTO chinese_pdfs(paper_id,layout_json) VALUES(?,?)
                      ON CONFLICT(paper_id) DO UPDATE SET layout_json=excluded.layout_json""",
                   (paper_id, dump(layout)))


COVERAGE_FROM = """FROM source_units u LEFT JOIN translations t ON t.unit_id=u.id
           LEFT JOIN translation_revisions r ON r.id=(SELECT id FROM translation_revisions
                                                     WHERE unit_id=u.id ORDER BY id DESC LIMIT 1)"""
COVERAGE_VISIBLE = """(u.pdf_role IS NULL OR u.id IN (
               SELECT json_extract(value,'$.id') FROM chinese_pdfs cp,json_each(cp.layout_json,'$.placements')
               WHERE cp.paper_id=u.paper_id))"""


def coverage(db, paper_id):
    return list(db.execute(
        f"""SELECT u.id,u.kind,u.page_from,u.original_text,u.pdf_role,u.issue_codes_json,u.protected_spans_json,t.text_zh,t.state,
                   t.issue_codes_json AS translation_issues,t.segments_json,r.id AS revision_id,r.text_zh AS revised_text,
                   n.notes_json
            {COVERAGE_FROM} LEFT JOIN translation_source_notes n ON n.unit_id=u.id
            WHERE u.paper_id=? AND {COVERAGE_VISIBLE} ORDER BY u.kind,u.ordinal""", (paper_id,)))


def effective(row):
    return row["revised_text"] if row["revision_id"] else row["text_zh"]


def remaining(paper, rows, layout):
    preserve = set(layout["preserve"]) if layout else set()
    pending = [row for row in rows if row["id"] not in preserve and not (effective(row) or "").strip()]
    fields = missing_metadata(paper, any(row["kind"] == "abstract" for row in pending))
    return fields, [row for row in pending if row["kind"] == "body"]


def missing_metadata(paper, abstract_pending):
    fields = []
    if paper["title"] and not paper["title_zh"]:
        fields.append("中文题名")
    if json.loads(paper["author_keywords_json"]) and not json.loads(paper["author_keywords_zh_json"]):
        fields.append("中文关键词")
    if abstract_pending:
        fields.append("中文摘要")
    return fields


def artifact(root, paper_id, key):
    return root / "exports" / "chinese-pdfs" / f"paper-{paper_id:06d}-{key}.pdf"
