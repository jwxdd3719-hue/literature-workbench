"""Local collection hierarchy and direct paper memberships."""

import hashlib
from typing import Annotated, Literal

from pydantic import Field, field_validator, model_validator

from .contracts import ClosedModel
from .db import connect, dump, fetch_one, scalar, fetch_dicts
from .errors import RequestError, invalid_if, reject_if
from .organization import name_key, valid_name

Id = Annotated[int, Field(gt=0, le=2**63 - 1)]
SUBTREE = """WITH RECURSIVE branch(id) AS (
    SELECT id FROM collections WHERE id=?
    UNION SELECT c.id FROM collections c JOIN branch b ON c.parent_id=b.id
)"""


class CollectionCreate(ClosedModel):
    name: str
    parent_id: Id | None = None

    @field_validator("name")
    @classmethod
    def normalize(cls, value):
        return valid_name(value)


class CollectionEdit(CollectionCreate):
    name: str | None = None

    @field_validator("name")
    @classmethod
    def normalize(cls, value):
        invalid_if(value is None, "请输入收藏夹名称")
        return valid_name(value)

    @model_validator(mode="after")
    def require_change(self):
        invalid_if(not self.model_fields_set, "请提交收藏夹名称或新位置")
        return self


class PaperSelection(ClosedModel):
    paper_ids: list[Id] = Field(min_length=1, max_length=500)


class MembershipEdit(PaperSelection):
    operation: Literal["add", "remove"]


def require(db, collection_id):
    row = fetch_one(db, "SELECT id,parent_id,name FROM collections WHERE id=?", (collection_id,))
    reject_if(row is None, 404, "COLLECTION_NOT_FOUND", "找不到该收藏夹。")
    return row


def tree(root):
    with connect(root) as db:
        rows = db.execute("SELECT id,parent_id,name FROM collections ORDER BY normalized_name,id")
        return {"items": [dict(row) for row in rows]}


def save(root, change, collection_id=None):
    with connect(root, transaction="immediate") as db:
        old = require(db, collection_id) if collection_id is not None else None
        name = change.name if change.name is not None else old["name"]
        parent = change.parent_id if old is None or "parent_id" in change.model_fields_set else old["parent_id"]
        if parent is not None:
            require(db, parent)
            if old and fetch_one(db, SUBTREE + " SELECT 1 FROM branch WHERE id=?", (collection_id, parent)):
                raise RequestError(409, "COLLECTION_CYCLE", "收藏夹不能移入自身或其下级。")
        normalized = name_key(name)
        if fetch_one(db, """SELECT 1 FROM collections WHERE parent_id IS ? AND normalized_name=? AND id IS NOT ?""",
                      (parent, normalized, collection_id)):
            raise RequestError(409, "COLLECTION_NAME_EXISTS", "同一级已有此名称的收藏夹。")
        if old is None:
            collection_id = scalar(db, """INSERT INTO collections(parent_id,name,normalized_name)
                                          VALUES(?,?,?) RETURNING id""", (parent, name, normalized))
        else:
            db.execute("""UPDATE collections SET parent_id=?,name=?,normalized_name=?,
                          updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=?""",
                       (parent, name, normalized, collection_id))
        return dict(require(db, collection_id))


def preview(db, collection_id):
    require(db, collection_id)
    folders = fetch_dicts(db, SUBTREE + """ SELECT c.id,c.parent_id,c.name FROM collections c JOIN branch b ON b.id=c.id
                      ORDER BY c.normalized_name,c.id""", (collection_id,))
    pairs = [tuple(row) for row in db.execute(
        SUBTREE + """ SELECT cp.collection_id,cp.paper_id FROM collection_papers cp
                      JOIN branch b ON b.id=cp.collection_id ORDER BY cp.collection_id,cp.paper_id""",
        (collection_id,))]
    return {"items": folders, "memberships": len(pairs), "papers": len({paper for _, paper in pairs}),
            "confirmation": hashlib.sha256(dump([folders, pairs]).encode()).hexdigest()}


def delete_preview(root, collection_id):
    with connect(root, transaction="deferred") as db:
        return preview(db, collection_id)


def delete(root, collection_id, confirmation):
    with connect(root, transaction="immediate") as db:
        impact = preview(db, collection_id)
        reject_if(impact["confirmation"] != confirmation, 409, "COLLECTION_CHANGED", "收藏夹内容已变化，请查看新的删除范围。")
        db.execute("DELETE FROM collections WHERE id=?", (collection_id,))
        return {"folders": len(impact["items"]), "memberships": impact["memberships"]}


def validate_papers(db, paper_ids):
    ids = list(dict.fromkeys(paper_ids))
    count = scalar(db, """SELECT count(*) FROM papers WHERE id IN (SELECT value FROM json_each(?))
                          AND storage_state='ready' AND version_state='ready'""", (dump(ids),))
    reject_if(count != len(ids), 404, "COLLECTION_PAPER_NOT_FOUND", "所选论文中有记录已不可用，请刷新列表。")
    return ids


def edit_memberships(root, collection_id, edit):
    with connect(root, transaction="immediate") as db:
        require(db, collection_id)
        ids = validate_papers(db, edit.paper_ids)
        sql = ("""INSERT INTO collection_papers(collection_id,paper_id) VALUES(?,?)
                  ON CONFLICT(collection_id,paper_id) DO NOTHING""" if edit.operation == "add" else
               "DELETE FROM collection_papers WHERE collection_id=? AND paper_id=?")
        changed = db.executemany(sql, [(collection_id, paper_id) for paper_id in ids]).rowcount
        return {"changed": changed, "already_satisfied": len(ids) - changed}


def direct_options(db, paper_ids):
    rows = db.execute("""SELECT c.id,c.parent_id,c.name,count(*) AS paper_count
                         FROM collection_papers cp JOIN collections c ON c.id=cp.collection_id
                         WHERE cp.paper_id IN (SELECT value FROM json_each(?))
                         GROUP BY c.id ORDER BY c.normalized_name,c.id""", (dump(paper_ids),))
    return [dict(row) for row in rows]


def membership_options(root, selection):
    with connect(root, transaction="deferred") as db:
        ids = validate_papers(db, selection.paper_ids)
        return {"items": direct_options(db, ids)}
