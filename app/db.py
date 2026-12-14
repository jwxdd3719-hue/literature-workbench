import json
import sqlite3
from contextlib import contextmanager

from .config import ROOT


def dump(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


@contextmanager
def connect(root, *, transaction=None):
    """Explicit modes begin before the first read. Default to SQLite's implicit transactions."""
    db = sqlite3.connect(root / "library.sqlite3", timeout=5)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA busy_timeout=5000")
    try:
        with db:
            if transaction is not None:
                db.execute({"immediate": "BEGIN IMMEDIATE", "deferred": "BEGIN"}[transaction])
            yield db
    finally:
        db.close()


def fetch_one(db, sql, params=()):
    return db.execute(sql, params).fetchone()


def scalar(db, sql, params=()):
    """Queries guaranteed to yield one row, including aggregates and RETURNING."""
    return fetch_one(db, sql, params)[0]


def fetch_all(db, sql, params=()):
    return db.execute(sql, params).fetchall()


def fetch_dicts(db, sql, params=()):
    return [dict(row) for row in db.execute(sql, params)]


def column(db, sql, params=()):
    return [row[0] for row in db.execute(sql, params)]


def execute_once(root, sql, params=()):
    """One independent statement, optionally returning one row. Never share a cursor across threads."""
    with connect(root) as db:
        return fetch_one(db, sql, params)


def initialize(root):
    from .research_preflight import inspect_copy
    migrations = sorted((ROOT / "migrations").glob("*.sql"))
    latest = int(migrations[-1].name.split("_")[0])
    if (root / "library.sqlite3").exists():
        inspect_copy(root, latest, hashes=False)
    for folder in ("staging", "pdfs", "logs", "exports/snapshots"):
        (root / folder).mkdir(parents=True, exist_ok=True)
    with connect(root) as db:
        current = scalar(db, "PRAGMA user_version")
        if current > latest:
            raise RuntimeError("文献库版本较高，请使用相应版本的工作台")
        db.execute("PRAGMA journal_mode=WAL")
        starting_version = current
        for migration in migrations:
            version = int(migration.name.split("_", 1)[0])
            if version > current:
                if version != current + 1:
                    raise RuntimeError("缺少数据库迁移文件")
                current = version
                sql = migration.read_text(encoding="utf-8")
                rebuild = sql.startswith("-- rebuild-referenced-table")
                # The replacement must retain the old IDs and their dependent records.
                if rebuild:
                    db.execute("PRAGMA foreign_keys=OFF")
                try:
                    db.executescript(f"BEGIN IMMEDIATE;\n{sql}\nPRAGMA user_version={version};")
                    if db.execute("PRAGMA foreign_key_check").fetchone():
                        raise sqlite3.IntegrityError(f"Foreign key violation after migration {version}")
                    if version == 15:
                        missing = db.execute("""SELECT 1 FROM papers p LEFT JOIN research_state s ON s.paper=p.id
                            WHERE s.original IS NOT json_array(category_id,category_source,category_confirmed,
                            tags_confirmed,organization_version) LIMIT 1""").fetchone()
                        if missing:
                            raise sqlite3.IntegrityError("历史分类保护清单不一致")
                    if version == 22:
                        from .research_refusals import migrate_decisions
                        migrate_decisions(db)
                    if version == 24 and starting_version < 18:
                        from .research_calendar import configure
                        configure(db,3)
                    db.commit()
                except (sqlite3.Error, RuntimeError):
                    db.rollback()
                    raise
                finally:
                    if rebuild:
                        db.execute("PRAGMA foreign_keys=ON")
