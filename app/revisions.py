"""Manual translation versions. Model answers remain in their original rows."""

import hashlib
import io
import re
from zipfile import BadZipFile, ZipFile

from .db import connect, fetch_one, fetch_dicts
from .errors import RequestError, invalid_if, reject_if

I17_PDF = "43f59454300f27658f4d718a32d6288d088d8662ecc50451a782a24b42fc5f87"
I17_REVIEW = "review/I17-5004-人工校订记录.md"
I17_REVIEW_SHA = "41cb2cb0694a83cc3609f5f70815a51d52259d62b62a265acad8ffe4da0ccf9b"
SUPERSCRIPTS = str.maketrans("0123456789", "⁰¹²³⁴⁵⁶⁷⁸⁹")


def model_row(db, paper_id, unit_id):
    row = fetch_one(db, """SELECT t.text_zh,t.updated_at,t.model_name,p.version_state
                        FROM source_units u JOIN papers p ON p.id=u.paper_id
                        JOIN translations t ON t.unit_id=u.id
                        WHERE u.paper_id=? AND u.id=? AND u.kind='body' AND p.storage_state='ready'
                          AND p.version_state='ready' AND t.state IN ('ready','needs_review')""", (paper_id, unit_id))
    reject_if(not row or not (row["text_zh"] or "").strip(), 409, "MODEL_TEXT_REQUIRED", "这个段落还没有可校订的模型译文。")
    return row


def versions(db, unit_id):
    return fetch_dicts(db, """SELECT id,text_zh,source,restored_from,created_at FROM translation_revisions
                                              WHERE unit_id=? ORDER BY id DESC""", (unit_id,))


def history(root, paper_id, unit_id):
    with connect(root) as db:
        model = model_row(db, paper_id, unit_id)
        saved = versions(db, unit_id)
        return {"original": {"text_zh": model["text_zh"], "model_name": model["model_name"],
                             "created_at": model["updated_at"], "id": 0},
                "current_id": saved[0]["id"] if saved else 0, "versions": saved}


def save(root, paper_id, unit_id, expected, text=None, restore_id=None):
    with connect(root, transaction="immediate") as db:
        model = model_row(db, paper_id, unit_id)
        current = fetch_one(db, "SELECT id,text_zh FROM translation_revisions WHERE unit_id=? ORDER BY id DESC LIMIT 1", (unit_id,))
        reject_if((current["id"] if current else 0) != expected, 409, "REVISION_CONFLICT", "译文已更新，请重新打开校订后再保存。")
        if restore_id == 0:
            text = model["text_zh"]
        elif restore_id is not None:
            previous = fetch_one(db, "SELECT text_zh FROM translation_revisions WHERE unit_id=? AND id=?", (unit_id, restore_id))
            reject_if(not previous, 404, "REVISION_NOT_FOUND", "找不到该段的校订版本。")
            text = previous["text_zh"]
        text = (text or "").strip()
        reject_if(not text or len(text) > 24000, 422, "INVALID_REVISION", "请输入有效的段落译文，最多 24,000 字。")
        if text != ((current["text_zh"] if current else model["text_zh"]).strip()):
            db.execute("INSERT INTO translation_revisions(unit_id,text_zh,source,restored_from) VALUES(?,?,?,?)",
                       (unit_id, text, "manual" if restore_id is None else "restored", restore_id or None))
    return history(root, paper_id, unit_id)


def audit_text(value):
    unescaped = re.sub(r"\\([\\`*_{}\[\]()<>#+.!|>~=:\-&])", r"\1", value.strip())
    return re.sub(r"<sup>([0-9]+)</sup>", lambda match: match[1].translate(SUPERSCRIPTS), unescaped)


def import_audit(root, paper_id, payload):
    try:
        with ZipFile(io.BytesIO(payload)) as archive:
            info = archive.getinfo(I17_REVIEW)
            invalid_if(info.file_size > 60_000 or archive.namelist().count(I17_REVIEW) != 1)
            entry = archive.read(info)
        invalid_if(hashlib.sha256(entry).hexdigest() != I17_REVIEW_SHA)
        content = entry.decode("utf-8").replace("\r\n", "\n")
    except (BadZipFile, KeyError, ValueError, OSError, RuntimeError) as exc:
        raise RequestError(422, "INVALID_AUDIT", "请选择含原版 I17-5004 人工校订记录的验收 ZIP。") from exc
    parts = re.split(r"(?m)^### P(\d+) · PDF 文件第 (\d+) 页\s*$", content)[1:]
    reject_if(len(parts) != 27, 422, "INVALID_AUDIT", "该校订记录的段落格式不受支持。")
    corrections = []
    for ordinal, page, block in zip(parts[::3], parts[1::3], parts[2::3]):
        original, corrected = block.split("**人工校订**", 1)
        corrections.append((int(ordinal), int(page), audit_text(original.split("**模型原译**", 1)[1]), audit_text(corrected)))

    added, skipped = 0, 0
    with connect(root, transaction="immediate") as db:
        paper = fetch_one(db, "SELECT sha256,version_state FROM papers WHERE id=? AND storage_state='ready'", (paper_id,))
        if not paper or paper["sha256"] != I17_PDF or paper["version_state"] != "ready":
            raise RequestError(422, "WRONG_AUDIT_PAPER", "此校订包只适用于原版 I17-5004。")
        units = {row["ordinal"]: row for row in db.execute("""SELECT u.id,u.ordinal,u.page_from,t.text_zh FROM source_units u
                    LEFT JOIN translations t ON t.unit_id=u.id WHERE u.paper_id=? AND u.kind='body'""", (paper_id,))}
        for ordinal, page, original, corrected in corrections:
            unit = units.get(ordinal)
            if not unit or unit["page_from"] != page or (unit["text_zh"] or "").strip() != original:
                raise RequestError(409, "AUDIT_MISMATCH", f"第 {ordinal} 段与历史库中的模型原译不一致，请选择对应的历史库。")
            if fetch_one(db, "SELECT 1 FROM translation_revisions WHERE unit_id=?", (unit["id"],)):
                skipped += 1
            else:
                db.execute("INSERT INTO translation_revisions(unit_id,text_zh,source,archive_key) VALUES(?,?,'archive',?)",
                           (unit["id"], corrected, I17_REVIEW_SHA))
                added += 1
    return {"added": added, "skipped": skipped}
