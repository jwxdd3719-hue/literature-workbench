import unicodedata

from pydantic import Field, field_validator, model_validator

from .contracts import ClosedModel
from .db import connect, dump, fetch_one, fetch_dicts
from .errors import RequestError, invalid_if, reject_if

MAX_NAME = 80
MAX_TAGS = 30


def clean_name(value):
    return " ".join(unicodedata.normalize("NFKC", value).split())


def name_key(value):
    return clean_name(value).casefold()


def valid_name(value):
    name = clean_name(value)
    if not name or len(name) > MAX_NAME or any(unicodedata.category(char) == "Cc" for char in name):
        raise ValueError("名称为 1 至 80 个字符")
    return name


class CategoryCreate(ClosedModel):
    name: str

    @field_validator("name")
    @classmethod
    def normalize(cls, value):
        return valid_name(value)


class CategoryEdit(CategoryCreate):
    name: str | None = None
    active: bool | None = None

    @field_validator("name")
    @classmethod
    def normalize(cls, value):
        return valid_name(value) if value is not None else None

    @model_validator(mode="after")
    def require_change(self):
        invalid_if(self.name is None and self.active is None, "提交至少一个改动")
        return self


class OrganizationEdit(ClosedModel):
    expected_version: int = Field(ge=0)
    category_id: int | None = Field(default=None, gt=0)
    tags: list[str] | None = Field(default=None, max_length=MAX_TAGS)

    @model_validator(mode="after")
    def validate_patch(self):
        invalid_if(not self.model_fields_set & {"tags", "category_id"}, "提交至少一个改动")
        if "tags" in self.model_fields_set:
            invalid_if(self.tags is None, "清空标签请提交空列表")
            self.tags = [valid_name(name) for name in self.tags]
        return self


def categories(db, include_inactive=False, query=""):
    rows = db.execute(
        """SELECT id,name,active FROM categories
           WHERE (? OR active=1) AND instr(normalized_name,?)>0
           ORDER BY normalized_name,id""", (include_inactive, name_key(query)))
    return [dict(row) | {"active": bool(row["active"])} for row in rows]


def tags(db, query=""):
    return fetch_dicts(db, """SELECT t.id,t.name FROM tags t WHERE instr(t.normalized_name,?)>0
           AND EXISTS(SELECT 1 FROM paper_tags pt JOIN papers p ON p.id=pt.paper_id
                      WHERE pt.tag_id=t.id AND p.storage_state='ready' AND p.version_state='ready')
           ORDER BY t.normalized_name,t.id""", (name_key(query),))


def save_category(root, name=None, active=None, category_id=None):
    raise RequestError(409, "RESEARCH_REVIEW_REQUIRED", "请在研究管理中维护主题。")


def page_organization(db, papers):
    assigned = {}
    categories = {}
    if papers:
        ids = dump([paper["id"] for paper in papers])
        for row in db.execute(
            """SELECT pt.paper_id,t.id,t.name,pt.source,pt.user_confirmed FROM paper_tags pt
               JOIN tags t ON pt.tag_id=t.id WHERE pt.paper_id IN (SELECT value FROM json_each(?))
               ORDER BY pt.paper_id,t.normalized_name,t.id""", (ids,)):
            assigned.setdefault(row["paper_id"], []).append({
                "id": row["id"], "name": row["name"], "source": row["source"],
                "user_confirmed": bool(row["user_confirmed"]),
            })
        keys = {paper["category_id"] for paper in papers if paper["category_id"] is not None}
        if keys:
            categories = {row["id"]: dict(row) | {"active": bool(row["active"])} for row in db.execute(
                "SELECT id,name,active FROM categories WHERE id IN (SELECT value FROM json_each(?))",
                (dump(list(keys)),))}
    return assigned, categories


def paper_organization(db, paper, summary=None, *, page=None):
    assigned, categories = page if page is not None else page_organization(db, [paper])
    category = categories.get(paper["category_id"])
    from .research import state
    research = summary or state(db, paper["id"])
    if research["mode"] != "legacy":
        category = None
        if research["links"]:
            first = research["links"][0]
            category = dict(id=first["topic"],active=True,
                            name=first["path"][-1] if first["role"]=="core" else "仅关联")
    return {
        "research": research, "category": category,
        "category_source": "user" if research["mode"] in ("manual","cleared") else paper["category_source"],
        "category_confirmed": research["mode"] in ("manual","cleared") or (research["mode"] in ("legacy","hold") and bool(paper["category_confirmed"])), "tags_confirmed": bool(paper["tags_confirmed"]),
        "tags": assigned.get(paper["id"], []),
        "organization_version": paper["organization_version"],
    }


def replace_tags(db, paper_id, names, source):
    db.execute("DELETE FROM paper_tags WHERE paper_id=?", (paper_id,))
    for key, name in {name_key(name): name for name in reversed(names)}.items():
        db.execute("INSERT INTO tags(name,normalized_name) VALUES(?,?) ON CONFLICT(normalized_name) DO NOTHING",
                   (name, key))
        db.execute(
            """INSERT INTO paper_tags(paper_id,tag_id,source,user_confirmed)
               SELECT ?,id,?,? FROM tags WHERE normalized_name=?""",
            (paper_id, source, source == "user", key))


def update_organization(root, paper_id, edit):
    with connect(root, transaction="immediate") as db:
        paper = fetch_one(db, "SELECT * FROM papers WHERE id=? AND storage_state='ready' AND version_state='ready'",
                           (paper_id,))
        reject_if(not paper, 404, "PAPER_NOT_FOUND", "找不到该论文。")
        if edit.expected_version != paper["organization_version"]:
            raise RequestError(409, "ORGANIZATION_CHANGED", "分类或标签已更新。请载入最新版本再编辑。")
        reject_if("category_id" in edit.model_fields_set, 409, "RESEARCH_REVIEW_REQUIRED", "请在文献库右栏编辑研究主题。")
        if "tags" in edit.model_fields_set:
            current=paper_organization(db,paper)
            changed={name_key(tag) for tag in edit.tags}!={name_key(tag["name"]) for tag in current["tags"]}
            replace_tags(db, paper_id, edit.tags, "user")
            db.execute("UPDATE papers SET tags_confirmed=1 WHERE id=?", (paper_id,))
            if changed or not paper["tags_confirmed"]:
                db.execute("UPDATE research_state SET rev=rev+1 WHERE paper=?",(paper_id,))
        db.execute("UPDATE papers SET organization_version=organization_version+1 WHERE id=?", (paper_id,))
        return paper_organization(db, fetch_one(db, "SELECT * FROM papers WHERE id=?", (paper_id,)))
