"""Copy a consistent workbench library and the files referenced by it."""

import hashlib
import ntpath
import re
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

from .chinese_pdfs import artifact
from .worker_lifecycle import instance_lock


LEGACY_CHINESE_PDF = re.compile(r"paper-[0-9]{6,}-[0-9a-f]{24}\.pdf")
TEX_ARTIFACT = re.compile(
    r"tex-artifacts/[0-9]+/(?:preflight\.log|[0-9a-f]{32}/(?:main\.tex|README\.md|source-map\.json|"
    r"pdf-review\.json|(?:compile|preflight)\.log|(?:translation|draft)\.pdf|(?:source|draft)\.zip|"
    r"chapters/[a-zA-Z0-9_-]+\.tex|assets/[a-zA-Z0-9_-]+\.(?:png|pdf)))"
)


def is_tex_artifact(relative):
    return bool(TEX_ARTIFACT.fullmatch(relative) and not any(ntpath.isreserved(part) for part in relative.split("/")))


def copy_asset(root, destination, relative, expected=None):
    source = (root / relative).resolve(strict=True)
    if not source.is_relative_to(root) or not source.is_file():
        raise ValueError(f"Invalid library asset: {relative}")
    with source.open("rb") as content:
        if expected and hashlib.file_digest(content, "sha256").hexdigest() != expected:
            raise ValueError(f"Library asset has changed: {relative}")
    target = (destination / relative).resolve()
    if not target.is_relative_to(destination.resolve()):
        raise ValueError(f"Invalid backup destination for asset: {relative}")
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)


def backup_library(root, destination, include_pending=False):
    root = root.resolve(strict=True)
    source = root / "library.sqlite3"
    if not source.is_file():
        raise ValueError(f"Library database not found: {source}")
    destination.mkdir()
    with instance_lock(root), closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as original:
        with closing(sqlite3.connect(destination / "library.sqlite3")) as snapshot:
            original.backup(snapshot)
            if snapshot.execute("PRAGMA integrity_check").fetchall() != [("ok",)] or snapshot.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("Library database failed its integrity check.")
            if not include_pending and snapshot.execute("SELECT 1 FROM import_files WHERE state IN ('queued','processing')").fetchone():
                raise ValueError("Finish pending PDF imports before backing up the library.")
            if include_pending:
                for relative, digest in snapshot.execute("SELECT staging_relpath,sha256 FROM import_files WHERE staging_relpath IS NOT NULL"):
                    rel = Path(relative)
                    if rel.parent != Path("staging") or rel.suffix != ".pdf":
                        raise ValueError(f"Invalid staged PDF path: {relative}")
                    if (root / rel).is_file():
                        copy_asset(root, destination, rel, digest)
            for relative, digest in snapshot.execute("SELECT pdf_relpath,sha256 FROM papers WHERE storage_state='ready'"):
                rel = Path(relative)
                if rel.parent != Path("pdfs") or rel.suffix != ".pdf":
                    raise ValueError(f"Invalid PDF path: {relative}")
                copy_asset(root, destination, rel, digest)
            for relative, status in snapshot.execute("SELECT snapshot_relpath,status FROM exports"):
                rel = Path(relative)
                if rel.parent != Path("exports/snapshots") or rel.suffix != ".json":
                    raise ValueError(f"Invalid export snapshot path: {relative}")
                if (root / rel).is_file() or status in {"queued", "running", "succeeded"}:
                    copy_asset(root, destination, rel)
            for export_id, relative, digest in snapshot.execute("SELECT export_id,path,sha256 FROM export_files WHERE state='ready'"):
                rel = Path(relative)
                if rel.anchor or ".." in rel.parts or rel.suffix not in {".csv", ".md", ".zip"}:
                    raise ValueError(f"Invalid export file path: {relative}")
                copy_asset(root, destination, Path("exports", str(export_id), rel), digest)
            if snapshot.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='chinese_pdfs'").fetchone():
                for paper_id, key in snapshot.execute("SELECT paper_id,artifact_key FROM chinese_pdfs WHERE artifact_key IS NOT NULL"):
                    path = artifact(root, paper_id, key)
                    if path.is_file():
                        copy_asset(root, destination, path.relative_to(root))
            for path in (root / "exports" / "chinese-pdfs").glob("paper-*.pdf"):
                relative = path.relative_to(root)
                if LEGACY_CHINESE_PDF.fullmatch(path.name) and path.is_file() and not (destination / relative).exists():
                    copy_asset(root, destination, relative)
            for path in (root / "tex-artifacts").rglob("*"):
                relative = path.relative_to(root)
                if is_tex_artifact(relative.as_posix()) and path.is_file():
                    copy_asset(root, destination, relative)
