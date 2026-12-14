"""Offline checks for a closed, authorized test copy. Never starts workers."""
from contextlib import closing
import hashlib
import json
import shutil
import sqlite3


def inspect_copy(root, latest, *, hashes=True):
    source = (root / "library.sqlite3").resolve(strict=True)
    with closing(sqlite3.connect(source.as_uri()+"?mode=ro",uri=True)) as con:
        con.execute("PRAGMA query_only=ON")
        con.execute("BEGIN")
        version=con.execute("PRAGMA user_version").fetchone()[0]
        if version>latest: raise RuntimeError("文献库版本过高，已停止升级。")
        if version==latest and not hashes:
            return {"version":version}
        if con.execute("PRAGMA integrity_check").fetchall()!=[("ok",)] or con.execute("PRAGMA foreign_key_check").fetchone():
            raise sqlite3.IntegrityError("完整性或外键核验失败，已停止升级。")
        size=con.execute("PRAGMA page_size").fetchone()[0]*con.execute("PRAGMA page_count").fetchone()[0]
        if version<latest and shutil.disk_usage(root).free < max(8*1024**2, size*2):
            raise RuntimeError("升级暂存空间不足，未开始迁移。")
        result={"version":version,"bytes":size}
        if version>=2:
            result["legacy"]=con.execute("""SELECT category_source,category_confirmed,category_id IS NULL,
                active,count(*) FROM papers LEFT JOIN categories c ON category_id=c.id GROUP BY 1,2,3,4""").fetchall()
        if hashes:
            tables={r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for table in ("papers","categories","tags","paper_tags","collection_papers","translations","translation_revisions","reading_notes","note_items","paper_references"):
                if table in tables:
                    h=hashlib.sha256()
                    columns=con.execute(f"PRAGMA table_info({table})").fetchall()
                    order=",".join(str(x[0]+1) for x in sorted(columns,key=lambda x:x[5]) if x[5]) or "1"
                    for row in con.execute(f"SELECT * FROM {table} ORDER BY {order}"):
                        h.update(json.dumps(row,default=str).encode()+b"\n")
                    result[table]=h.hexdigest()
            files={}
            for sub in ("pdfs","exports","tex-artifacts"):
                for path in sorted((root/sub).rglob("*")):
                    if path.is_file() and not path.is_symlink():
                        with path.open("rb") as stream:
                            files[str(path.relative_to(root))]=hashlib.file_digest(stream,"sha256").hexdigest()
            result["file_count"]=len(files)
            result["files"]=hashlib.sha256(json.dumps(files,sort_keys=True).encode()).hexdigest()
        return result
