"""Checksummed, self-contained backups for the Windows desktop application."""

import hashlib
import json
import ntpath
import re
import shutil
import sqlite3
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from zipfile import ZIP_DEFLATED, ZipFile

from .db import fetch_all, fetch_one
from .errors import invalid_if
from .config import ROOT
from .library_backup import backup_library, is_tex_artifact

from .release_info import VERSION, CANDIDATE
FORMAT = "literature-workbench-desktop-1"


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def release():
    static = ROOT / "release.json"
    if static.is_file():
        return json.loads(static.read_text(encoding="utf-8-sig"))
    return {"version": VERSION, "candidate": CANDIDATE, "build": "source"}


def sidecar(path):
    return path.with_name(path.name + ".sha256")


def create(root, destination, evidence=None):
    destination = destination.resolve()
    if destination.suffix.lower() != ".zip" or destination.exists() or sidecar(destination).exists():
        raise ValueError("请选择尚不存在的 ZIP 文件。")
    invalid_if(destination.is_relative_to(root.resolve()), "请将备份保存在文献库目录之外。")
    if evidence is not None:
        evidence = evidence.resolve(strict=True)
        invalid_if(evidence.suffix.lower() != ".zip" or not evidence.is_file(), "验收产物须为 ZIP 文件。")
        with ZipFile(evidence):
            pass
    with tempfile.TemporaryDirectory(prefix=".workbench-backup-", dir=destination.parent) as temporary:
        staging = Path(temporary)
        backup_library(root, staging / "library", include_pending=True)
        files = {path.relative_to(staging).as_posix(): path for path in (staging / "library").rglob("*") if path.is_file()}
        if evidence is not None:
            files["acceptance/acceptance.zip"] = evidence
        manifest = {"format": FORMAT, "release": release(), "created_at": datetime.now(timezone.utc).isoformat(),
                    "acceptance_name": evidence.name if evidence else None, "files": {}}
        archive = staging / "backup.zip"
        with ZipFile(archive, "w", compression=ZIP_DEFLATED) as zipped:
            for name, path in sorted(files.items()):
                with path.open("rb") as content, zipped.open(name, "w", force_zip64=True) as target:
                    digest = hashlib.sha256()
                    while chunk := content.read(1024 * 1024):
                        digest.update(chunk)
                        target.write(chunk)
                manifest["files"][name] = digest.hexdigest()
            zipped.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        digest = sha256(archive)
        check = staging / "checksum"
        check.write_text(digest + "\n", encoding="ascii")
        archive.rename(destination)
        try:
            check.rename(sidecar(destination))
        except OSError:
            destination.unlink()
            raise
    return {"path": str(destination), "sha256": digest, "files": len(files), "release": manifest["release"]}


def safe_member(name):
    parts = PurePosixPath(name).parts
    if (not parts or "/".join(parts) != name or any(part in {".", ".."} or
            ntpath.isreserved(part)
            for part in parts)):
        return False
    if name in {"library/library.sqlite3", "acceptance/acceptance.zip"}:
        return True
    if len(parts) < 3 or parts[0] != "library":
        return False
    if parts[1] == "tex-artifacts":
        return is_tex_artifact("/".join(parts[1:]))
    suffix = PurePosixPath(parts[-1]).suffix
    if parts[1] in {"pdfs", "staging"}:
        return len(parts) == 3 and suffix == ".pdf"
    if parts[1] == "exports" and len(parts) >= 4:
        return ((parts[2] == "snapshots" and len(parts) == 4 and suffix == ".json") or
                (parts[2] == "chinese-pdfs" and len(parts) == 4 and suffix == ".pdf") or
                (parts[2].isdecimal() and suffix in {".md", ".csv", ".zip"}))
    return False


def restore(source, parent, name):
    invalid_if(not safe_library_name(name), "请输入有效的 Windows 文献库文件夹名称。")
    source = source.resolve(strict=True)
    parent = parent.resolve(strict=True)
    destination = parent / name
    invalid_if(destination.exists(), "恢复目录已存在，请输入新名称。")
    invalid_if(not sidecar(source).is_file(), "找不到同名 .sha256 校验文件，请与备份 ZIP 放在一起。")
    expected = sidecar(source).read_text(encoding="utf-8-sig").strip().split()
    invalid_if(not expected or not re.fullmatch("[0-9a-fA-F]{64}", expected[0]), "SHA-256 校验文件无效。")
    with source.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        invalid_if(expected[0].lower() != digest, "备份 ZIP 的 SHA-256 不匹配，恢复已停止。")
        stream.seek(0)
        with ZipFile(stream) as zipped, tempfile.TemporaryDirectory(prefix=".workbench-restore-", dir=parent) as temporary:
            info = zipped.getinfo("manifest.json")
            invalid_if(info.file_size > 10 * 1024 * 1024, "备份清单过大。")
            manifest = json.loads(zipped.read(info))
            invalid_if(not isinstance(manifest, dict) or not isinstance(manifest.get("release"), dict), "备份清单无效。")
            files = manifest.get("files")
            if manifest.get("format") != FORMAT or not isinstance(files, dict) or "library/library.sqlite3" not in files:
                raise ValueError("请选择由桌面应用创建的文献库备份。")
            members = zipped.namelist()
            if len(members) != len({member.casefold() for member in members}) or set(members) != set(files) | {"manifest.json"}:
                raise ValueError("备份内容与文件清单不符。")
            stage = Path(temporary)
            for relative, checksum in files.items():
                invalid_if(not safe_member(relative), "备份包含不受支持的文件路径。")
                path = stage.joinpath(*PurePosixPath(relative).parts)
                path.parent.mkdir(parents=True, exist_ok=True)
                with zipped.open(relative) as content, path.open("xb") as output:
                    shutil.copyfileobj(content, output)
                invalid_if(sha256(path) != checksum, "备份内文件的 SHA-256 不匹配。")
            library = stage / "library"
            with closing(sqlite3.connect((library / "library.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
                if (fetch_all(db, "PRAGMA integrity_check") != [("ok",)] or
                        fetch_one(db, "PRAGMA foreign_key_check") or
                        not fetch_one(db, "SELECT 1 FROM sqlite_master WHERE type='table' AND name='papers'")):
                    raise ValueError("恢复的文献库未通过 SQLite 完整性检查。")
            # The restored directory is a new instance. Do not inherit permission to dispatch.
            with closing(sqlite3.connect(library / "library.sqlite3")) as restored:
                if restored.execute("PRAGMA user_version").fetchone()[0] >= 15:
                    with restored:
                        restored.execute("UPDATE research_state SET outbound=0 WHERE outbound<>0")
                        restored.execute("UPDATE import_policy SET outbound=0 WHERE outbound<>0")
                        if restored.execute("PRAGMA user_version").fetchone()[0]>=16:
                            restored.execute("DELETE FROM research_grants")
                            restored.execute("UPDATE import_policy SET classify=0")
                            if restored.execute("PRAGMA user_version").fetchone()[0]>=26:
                                restored.execute("UPDATE import_policy SET auto_token=NULL")
                            restored.execute("UPDATE research_queue SET auto_token=NULL")
                            if restored.execute("PRAGMA user_version").fetchone()[0]>=18:
                                restored.execute("UPDATE research_calibration SET enabled=0,frozen=1")
                            restored.execute("UPDATE research_quotes SET revoked=1")
                            restored.execute("UPDATE research_calls SET state='unknown' WHERE state='sending'")
                            restored.execute("UPDATE research_items SET state='unknown' WHERE state='sending'")
                            restored.execute("UPDATE research_items SET state='cancelled' WHERE state='queued'")
                            restored.execute("UPDATE research_runs SET revoked=1,status='cancelled' WHERE status IN ('queued','paused','running')")
                            if restored.execute("PRAGMA user_version").fetchone()[0]>=17:
                                restored.execute("""UPDATE research_searches SET status='unknown',error='恢复副本，未自动重试'
                                                    WHERE status='sending'""")
            if (stage / "acceptance").is_dir():
                (stage / "acceptance").rename(library / "acceptance")
            library.rename(destination)
    return {"path": str(destination), "sha256": digest, "files": len(files), "release": manifest["release"]}


def safe_library_name(name):
    return bool(name and len(name) <= 100 and name not in {".", ".."} and not ntpath.isreserved(name))
