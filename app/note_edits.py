"""Keep user text separate from source records and generated first drafts."""
import json
from typing import Literal

from pydantic import Field

from .contracts import ClosedModel
from .db import connect, dump, fetch_one
from .errors import reject_if
from .reading_notes import COMPONENTS


class Edit(ClosedModel):
    version: int = Field(ge=0)
    fields: dict[Literal["title", "title_zh", "keywords", "keywords_zh", "abstract", "abstract_zh",
                         "question", "method", "results", "contribution"], str | None]


def current(db, pid):
    row = fetch_one(db, "SELECT * FROM note_edits WHERE paper_id=?", (pid,))
    return {"version": row["version"], "fields": json.loads(row["fields"])} if row else {"version": 0, "fields": {}}


def save(root, pid, edit):
    from .library import find_paper
    with connect(root, transaction="immediate") as db:
        find_paper(db, pid)
        previous = current(db, pid)
        reject_if(edit.version != previous["version"], 409, "NOTE_CHANGED", "笔记已在其他窗口修改，请先复制当前内容再刷新。")
        fields = previous["fields"]
        for name, value in edit.fields.items():
            if value is None:
                fields.pop(name, None)
            else:
                reject_if(len(value) > 30000, 422, "NOTE_LONG", "每项最多可保存 30000 个字符。")
                fields[name] = value.strip()
        db.execute("INSERT OR REPLACE INTO note_edits VALUES(?,?,?)", (pid, edit.version + 1, dump(fields)))
        return current(db, pid)


def apply(paper, edits):
    fields = edits["fields"]
    for key in ("title", "title_zh"):
        if key in fields:
            paper[key] = fields[key]
    for key in ("keywords", "keywords_zh"):
        if key in fields:
            paper["author_" + key] = [w.strip() for w in fields[key].split("、") if w.strip()]
    if "abstract" in fields:
        paper["abstract"] = {"original_text": fields["abstract"], "page_from": None, "page_to": None, "parse_state": "ready"}
    if "abstract_zh" in fields:
        paper["abstract_translation"] = {"text_zh": fields["abstract_zh"], "state": "ready", "error_code": None}
    for name in COMPONENTS:
        if name in fields:
            if not paper.get("reading_notes"):
                paper["reading_notes"] = {"items": {}}
            paper["reading_notes"]["items"][name] = dict(text_zh=fields[name], state="ready", evidence=[], issue_code=None)
