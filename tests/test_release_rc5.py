"""Synthetic upgrade, disaster recovery and fail-closed packaging tests."""
import json
import shutil

import pytest

from app import db, desktop_backup
from app.page_cache import PageCache
from scripts import verify_preview as release
from test_workspace import insert_papers


def test_upgrade_restore_and_integrity(tmp_path, monkeypatch):
    old, root = tmp_path/"old", tmp_path/"library"
    (old/"migrations").mkdir(parents=True)
    for file in (db.ROOT/"migrations").glob("*.sql"):
        if int(file.name[:3]) <= 26:
            shutil.copyfile(file, old/"migrations"/file.name)
    with monkeypatch.context() as patch:
        patch.setattr(db, "ROOT", old)
        db.initialize(root)
    insert_papers(root, 3)
    with db.connect(root) as c:
        assert c.execute("PRAGMA user_version").fetchone()[0] == 26
        c.execute("""INSERT INTO tex_tasks(paper_id,source_sha256,plan_json)
                  SELECT id,sha256,'{"items":[]}' FROM papers WHERE id=1""")
        c.execute("INSERT INTO tex_items(task_id,item_id,ordinal,revision,status) VALUES(1,'demo',1,1,'edited')")
        c.execute("""INSERT INTO tex_revisions(task_id,item_id,revision,tex,origin)
                  VALUES(1,'demo',1,'合成校订','manual')""")
        c.execute("UPDATE import_policy SET outbound=1")
    archive = tmp_path/"before.zip"
    desktop_backup.create(root, archive)
    db.initialize(root)
    db.initialize(root)
    result = desktop_backup.restore(archive,tmp_path,"rollback")
    restored = tmp_path/"rollback"
    with db.connect(restored) as c:
        assert c.execute("PRAGMA user_version").fetchone()[0] == 26
        assert not c.execute("SELECT 1 FROM import_policy WHERE outbound<>0").fetchone()
    db.initialize(restored)
    after = tmp_path/"after.zip"
    desktop_backup.create(root,after)
    desktop_backup.restore(after,tmp_path,"restored")
    for folder in (root, restored, tmp_path/"restored"):
        with db.connect(folder) as c:
            assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert not c.execute("PRAGMA foreign_key_check").fetchall()
            assert c.execute("PRAGMA user_version").fetchone()[0] == 31
            assert c.execute("SELECT count(*) FROM papers").fetchone()[0] == 3
            assert [tuple(r) for r in c.execute("SELECT tex,origin FROM tex_revisions")] == [("合成校订","manual")]
            for path, digest in c.execute("SELECT pdf_relpath,sha256 FROM papers"):
                assert desktop_backup.sha256(folder/path) == digest
    print("026 -> 027; rollback and re-upgrade; integrity OK; foreign keys OK; 3 papers, 1 manual revision", result["sha256"])
    with after.open("ab") as f:
        f.write(b"corrupt")
    with pytest.raises(ValueError, match="SHA-256"):
        desktop_backup.restore(after,tmp_path,"corrupt")
    assert not (tmp_path/"corrupt").exists()


def test_page_cache_budget():
    cache = PageCache(4)
    for key in range(7):
        assert cache.get(key,lambda:b"abc") == b"abc"
        assert cache.size == 3
    assert cache.get(7,lambda:b"large") == b"large"
    assert list(cache.entries) == [6]


def test_release_mismatch(tmp_path):
    metadata = release.identity()
    manifest = tmp_path/"release.json"
    manifest.write_text(json.dumps(metadata | {"candidate":"RC0"}))
    for kwargs, reason in (({"version":"0"}, "version"), ({"source":"bad"}, "source_sha256"),
                           ({"candidate":"bad"}, "candidate"), ({}, "Manifest mismatch")):
        with pytest.raises(ValueError, match=reason):
            release.verify(tmp_path, **kwargs)
    manifest.write_text(json.dumps(metadata))
    setup = tmp_path/f"LiteratureWorkbench-{release.VERSION}-{release.CANDIDATE}-Windows-x64-Setup.exe"
    setup.write_bytes(b"fixture")
    digest = setup.with_suffix(".exe.sha256")
    digest.write_text("wrong")
    with pytest.raises(ValueError, match="SHA-256"):
        release.verify(tmp_path)
    digest.write_text(release.sha(setup))
    internal = tmp_path/"dist/LiteratureWorkbench/_internal"
    internal.mkdir(parents=True)
    shutil.copyfile(manifest,internal/manifest.name)
    with pytest.raises(FileNotFoundError, match="static"):
        release.verify(tmp_path)
