"""Preview or repair the original-PDF bibliography of Stability of Procurement Networks."""

import argparse
import hashlib
import json
from pathlib import Path

from .errors import invalid_if
from . import citation_text, citations
from .db import connect, fetch_all, fetch_one
from .imports import INSERT_REFERENCE, reference_values
from .main import instance_lock
from .pdf.document import parse_references

PDF_SHA256 = "e1a1d8ce286c5da0a55906c82f0b3cc8e041c20e1a81434b511d4eef597f5e3c"
REF_COUNT = 59
FIRST_MERGED = 23
AFTER_MERGED = 42
OSADCHIY = 39
FIELDS = ("original_number", "raw_citation", "raw_doi", "locations_json", "parse_state", "issue_codes_json")


def line_locations(locations):
    return [(loc["page"], tuple(round(value, 2) for value in loc["bbox"])) for loc in locations]


def original_rows(stored, fresh):
    """Match only the known published layout or its already repaired bibliography."""
    old_locations = [line_locations(json.loads(row["locations_json"])) for row in stored]
    new_locations = [line_locations(ref["locations"]) for ref in fresh]
    if old_locations == new_locations:
        return list(stored), None
    before = stored[:FIRST_MERGED]
    after = stored[FIRST_MERGED + 2:]
    merged_locations = [loc for ref in new_locations[FIRST_MERGED:AFTER_MERGED] for loc in ref]
    if (len(stored) != 42 or old_locations[:FIRST_MERGED] != new_locations[:FIRST_MERGED]
            or old_locations[FIRST_MERGED] != merged_locations
            or old_locations[FIRST_MERGED + 2:] != new_locations[AFTER_MERGED:]
            or not stored[FIRST_MERGED + 1]["raw_citation"].startswith("Downloaded from ")):
        raise ValueError("库内参考文献位置与待修复的 1.4.0 导入不符。")
    merged = stored[FIRST_MERGED]
    split = [None] * (AFTER_MERGED - FIRST_MERGED)
    doi = citation_text.doi_key(fresh[OSADCHIY]["raw_doi"])
    if any(citation_text.doi_key(merged[field]) not in {None, doi} for field in ("verified_doi", "online_doi")):
        raise ValueError("合并条目的 DOI 归属需先核对。")
    # Keep the old ID and any verifiable DOI result with the entry that owns the source DOI.
    split[OSADCHIY - FIRST_MERGED] = merged
    return [*before, *split, *after], stored[FIRST_MERGED + 1]


def apply_repair(db, paper_id, updates, online, margin_id):
    if margin_id:
        db.execute("DELETE FROM paper_references WHERE id=?", (margin_id,))
    moving = [(row["id"], ordinal) for ordinal, _, row in updates if row and row["ordinal"] != ordinal]
    moving += [(row["id"], ordinal) for ordinal, row in online if row["ordinal"] != ordinal]
    db.executemany("UPDATE paper_references SET ordinal=-ordinal WHERE id=?", [(ref_id,) for ref_id, _ in moving])
    db.executemany("UPDATE paper_references SET ordinal=? WHERE id=?", [(ordinal, ref_id) for ref_id, ordinal in moving])
    for ordinal, fields, row in updates:
        if row is None:
            ref_id = db.execute(INSERT_REFERENCE, (paper_id, ordinal, *fields)).lastrowid
        elif fields != tuple(row[field] for field in FIELDS):
            ref_id = row["id"]
            db.execute("""UPDATE paper_references SET original_number=?,raw_citation=?,raw_doi=?,locations_json=?,
                          parse_state=?,issue_codes_json=? WHERE id=?""", (*fields, ref_id))
            if row["raw_citation"].startswith("Dutta B, Ghosal S, Ray D") and fields[2]:
                # An unsuccessful lookup for the merged text may be invalid after splitting.
                db.execute("""UPDATE paper_references SET doi_state='pending',doi_source=NULL,
                              doi_checked_at=NULL,doi_error_code=NULL WHERE id=? AND verified_doi IS NULL""",
                           (ref_id,))
            elif row["raw_citation"] == fields[1] and row["raw_doi"] == fields[2]:
                continue
        else:
            continue
        ref = fetch_one(db, "SELECT * FROM paper_references WHERE id=?", (ref_id,))
        citation_text.index_reference(db, ref)
        citations.update_link(db, fetch_one(db, "SELECT * FROM paper_references WHERE id=?", (ref_id,)))


def repair(data_dir, paper_id, *, apply=False):
    root = Path(data_dir).resolve()
    invalid_if(not (root / "library.sqlite3").is_file(), "找不到工作台数据库。")
    with instance_lock(root), connect(root, transaction="immediate") as db:
        paper = fetch_one(db, "SELECT * FROM papers WHERE id=? AND storage_state='ready'", (paper_id,))
        invalid_if(not paper or paper["sha256"] != PDF_SHA256, "该论文 ID 与待修复的原 PDF 指纹不符。")
        source = (root / paper["pdf_relpath"]).resolve(strict=True)
        invalid_if(not source.is_relative_to(root / "pdfs"), "原 PDF 路径超出库内 PDF 目录。")
        with source.open("rb") as stream:
            invalid_if(hashlib.file_digest(stream, "sha256").hexdigest() != PDF_SHA256, "库内原 PDF 文件与保存的指纹不一致。")
        fresh = parse_references(source)
        if (len(fresh) != REF_COUNT or not fresh[FIRST_MERGED]["raw_citation"].startswith("Dutta B, Ghosal S, Ray D")
                or not fresh[AFTER_MERGED - 1]["raw_citation"].startswith("Page FH Jr, Wooders MH, Kamat S")
                or fresh[OSADCHIY]["raw_doi"] != "10.2139/ssrn.3867369"):
            raise ValueError("原 PDF 重新解析结果未通过参考文献校验。")
        rows = fetch_all(db, "SELECT * FROM paper_references WHERE source_paper_id=? ORDER BY ordinal", (paper_id,))
        stored = [row for row in rows if row["bibliography_source"] == "pdf"]
        original, margin = original_rows(stored, fresh)
        updates = [(ordinal, reference_values(ref), row)
                   for ordinal, (ref, row) in enumerate(zip(fresh, original, strict=True), 1)]
        online = list(enumerate((row for row in rows if row["bibliography_source"] != "pdf"), len(fresh) + 1))
        changes = sum(row is not None and fields != tuple(row[field] for field in FIELDS)
                      for _, fields, row in updates)
        moved = sum(row["ordinal"] != ordinal for ordinal, row in online) + sum(
            row is not None and row["ordinal"] != ordinal for ordinal, _, row in updates)
        report = {
            "paper_id": paper_id, "before": len(stored), "after": len(fresh), "updated": changes,
            "inserted": sum(row is None for _, _, row in updates), "removed": int(margin is not None),
            "reordered": moved, "online_preserved": len(online), "applied": False,
        }
        if apply and (changes or moved or margin or report["inserted"]):
            active = fetch_one(db, """SELECT 1 FROM jobs WHERE paper_id=? AND type=? AND
                                   status IN ('queued','running','waiting_retry')""",
                                (paper_id, citations.TYPE))
            invalid_if(active, "请先结束这篇论文正在进行的 DOI 核验任务。")
            apply_repair(db, paper_id, updates, online, margin["id"] if margin else None)
            report["applied"] = True
        return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data_dir", type=Path)
    parser.add_argument("paper_id", type=int)
    parser.add_argument("--apply", action="store_true", help="Write the repair to the selected library copy.")
    args = parser.parse_args()
    try:
        result = repair(args.data_dir, args.paper_id, apply=args.apply)
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
