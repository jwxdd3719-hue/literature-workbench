"""Split the known merged bibliography entry in an existing I17-5004 import."""

import argparse
import hashlib
import json
import sqlite3
from pathlib import Path

import pymupdf

from .errors import invalid_if
from . import citation_text, citations
from .db import connect, dump, fetch_all, fetch_one
from .main import instance_lock
from .pdf.document import reference_units
from .pdf.layout import extract_page, order_page

PDF_SHA256 = "43f59454300f27658f4d718a32d6288d088d8662ecc50451a782a24b42fc5f87"
GEHRING = "Jonas Gehring,"
GULCEHRE = "Çaglar Gülçehre,"


def extract_pair(pdf, merged):
    locations = json.loads(merged["locations_json"])
    wanted = [(loc["block_no"], tuple(loc["bbox"])) for loc in locations]
    invalid_if({loc["page"] for loc in locations} != {3} or len(wanted) != len(set(wanted)), "合并引文的 PDF 位置与预期不符。")
    with pymupdf.open(stream=pdf, filetype="pdf") as doc:
        lines, _, _ = extract_page(doc[2], image_check=False)
    ordered, _ = order_page(lines, set())
    positions = {(line.block, tuple(line.bbox)): line for line in ordered}
    invalid_if(any(location not in positions for location in wanted), "原 PDF 无法定位到合并引文的所有行。")
    pair = reference_units([positions[location] for location in wanted])
    if (len(pair) != 2 or not pair[0]["raw_citation"].startswith(GEHRING)
            or not pair[1]["raw_citation"].startswith(GULCEHRE)
            or any(ref["raw_doi"] or ref["original_number"] for ref in pair)
            or " ".join(ref["raw_citation"] for ref in pair) != merged["raw_citation"]):
        raise ValueError("重新提取的两条引文与已保存的原文不一致。")
    return pair


def source_fields(ref):
    issues = ref["issues"]
    return ref["raw_citation"], dump(ref["locations"]), "needs_review" if issues else "ready", dump(issues)


def repair(data_dir):
    root = Path(data_dir).resolve()
    invalid_if(not (root / "library.sqlite3").is_file(), "数据目录中找不到现有工作台数据库。")
    with instance_lock(root), connect(root, transaction="immediate") as db:
        paper = fetch_one(db, f"SELECT id,pdf_relpath FROM papers WHERE sha256=? AND {citations.VISIBLE}",
                           (PDF_SHA256,))
        invalid_if(not paper, "数据目录中找不到已入库的原版 I17-5004。")
        pid = paper["id"]
        refs = fetch_all(db, "SELECT * FROM paper_references WHERE source_paper_id=? ORDER BY ordinal", (pid,))
        left = [ref for ref in refs if ref["raw_citation"].startswith(GEHRING)]
        right = [ref for ref in refs if ref["raw_citation"].startswith(GULCEHRE)]
        if (len(left) == len(right) == 1 and GULCEHRE not in left[0]["raw_citation"]
                and right[0]["ordinal"] == left[0]["ordinal"] + 1):
            return {"paper_id": pid, "reference_ids": [left[0]["id"], right[0]["id"]], "changed": False}
        invalid_if(len(left) != 1 or right or GULCEHRE not in left[0]["raw_citation"], "当前文献与待修复的合并条目不符。")
        merged = left[0]
        previous = citations.active_doi(db, pid)
        invalid_if(previous and previous["status"] != "succeeded", "请先结束该论文已有的 DOI 核验任务。")
        file = citations.original_file(db, pid)
        invalid_if(not file, "找不到这篇论文原有的导入记录。")
        source = (root / paper["pdf_relpath"]).resolve()
        invalid_if(not source.is_relative_to(root), "原 PDF 路径超出数据目录。")
        pdf = source.read_bytes()
        invalid_if(hashlib.sha256(pdf).hexdigest() != PDF_SHA256, "数据目录中的 PDF 与原版 I17-5004 指纹不一致。")
        gehring, gulcehre = extract_pair(pdf, merged)

        ordinal = merged["ordinal"]
        db.executemany("UPDATE paper_references SET ordinal=ordinal+1 WHERE id=?",
                       [(ref["id"],) for ref in reversed(refs) if ref["ordinal"] > ordinal])
        db.execute("""UPDATE paper_references SET raw_citation=?,locations_json=?,parse_state=?,issue_codes_json=?,
                      raw_doi=NULL,verified_doi=NULL,doi_state='pending',doi_source=NULL,doi_checked_at=NULL,
                      doi_error_code=NULL WHERE id=?""", (*source_fields(gehring), merged["id"]))
        new_id = db.execute("""INSERT INTO paper_references(source_paper_id,ordinal,raw_citation,locations_json,
                               parse_state,issue_codes_json) VALUES(?,?,?,?,?,?)""",
                            (pid, ordinal + 1, *source_fields(gulcehre))).lastrowid
        ids = [merged["id"], new_id]
        for ref_id in ids:
            ref = fetch_one(db, "SELECT * FROM paper_references WHERE id=?", (ref_id,))
            citation_text.index_reference(db, ref)
            citations.update_link(db, fetch_one(db, "SELECT * FROM paper_references WHERE id=?", (ref_id,)))
        job = citations.create_job(db, file["id"], pid, ids)
        return {"paper_id": pid, "reference_ids": ids, "doi_job_id": job["id"], "changed": True}


def queue_doi_backfill(data_dir):
    root = Path(data_dir).resolve()
    invalid_if(not (root / "library.sqlite3").is_file(), "数据目录中找不到现有工作台数据库。")
    with instance_lock(root), connect(root, transaction="immediate") as db:
        paper = fetch_one(db, f"SELECT id FROM papers WHERE sha256=? AND {citations.VISIBLE}", (PDF_SHA256,))
        invalid_if(not paper, "数据目录中找不到已入库的原版 I17-5004。")
        pid = paper["id"]
        pair = fetch_all(db, """SELECT id,raw_citation,doi_state FROM paper_references WHERE source_paper_id=?
                             AND title_key IN (?,?) ORDER BY ordinal""",
                          (pid, "convolutional sequence to sequence learning",
                           "on using monolingual corpora in neural machine translation"))
        if (len(pair) != 2 or not pair[0]["raw_citation"].startswith(GEHRING)
                or GULCEHRE in pair[0]["raw_citation"] or not pair[1]["raw_citation"].startswith(GULCEHRE)):
            raise ValueError("请先拆分 I17-5004 的两条合并引文。")
        ids = [ref["id"] for ref in pair if ref["doi_state"] == "not_found"]
        previous = citations.active_doi(db, pid)
        if previous and json.loads(previous["scope_json"]).get("maintenance") == "i17_doi_backfill":
            rows = db.execute("SELECT reference_id FROM doi_job_items WHERE job_id=? ORDER BY id", (previous["id"],))
            return {"paper_id": pid, "reference_ids": [row[0] for row in rows], "doi_job_id": previous["id"], "changed": False}
        if not ids:
            return {"paper_id": pid, "reference_ids": [], "changed": False}
        invalid_if(previous and previous["status"] != "succeeded", "请先结束该论文已有的 DOI 核验任务。")
        file = citations.original_file(db, pid)
        invalid_if(not file, "找不到这篇论文原有的导入记录。")
        db.executemany("UPDATE paper_references SET doi_state='pending' WHERE id=?", [(ref_id,) for ref_id in ids])
        job = citations.create_job(db, file["id"], pid, ids)
        db.execute("UPDATE jobs SET scope_json=? WHERE id=?", (dump({"maintenance": "i17_doi_backfill"}), job["id"]))
        return {"paper_id": pid, "reference_ids": ids, "doi_job_id": job["id"], "changed": True}


def main():
    parser = argparse.ArgumentParser(description="修复现有 I17-5004 的合并引文，给这两条引文排队核验 DOI。")
    parser.add_argument("--data-dir", required=True, type=Path, help="已停止工作台的现有数据目录")
    parser.add_argument("--backfill-doi", action="store_true", help="补核已拆分且 Crossref 未找到 DOI 的两条引文")
    args = parser.parse_args()
    try:
        result = queue_doi_backfill(args.data_dir) if args.backfill_doi else repair(args.data_dir)
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
        parser.exit(1, f"{error}\n")
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
