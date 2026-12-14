"""Run desktop entry with a temporary synthetic library, in-memory credentials and loopback-only network."""
import hashlib
import fitz
import os
import sys
import tempfile
from pathlib import Path

base = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(base), str(base / "tests")]
os.environ.update(MODEL_API_KEY="", MODEL_BASE_URL="", CROSSREF_ENABLED="false", CROSSREF_MAILTO="")

def guard(event, args):
    host = {"127.0.0.1", "::1", "localhost", None}
    if ((event == "socket.getaddrinfo" and args[0] not in host)
            or (event == "socket.connect" and args[1][0] not in host)):
        raise PermissionError("offline")

sys.addaudithook(guard)
from app import db, desktop_server, desktop_entry, research
from test_tex_model_connections import MemoryProfile
from test_workspace import insert_papers

with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as scratch:
    work = Path(scratch)
    root = work / "library"
    db.initialize(root)
    insert_papers(root, 57)
    with db.connect(root) as conn:
        version = "a" * 32
        folder = root / "tex-artifacts" / "1" / version
        folder.mkdir(parents=True)
        with fitz.open() as original, fitz.open() as translation:
            for number in (1, 2, 3):
                page = original.new_page()
                page.insert_text((50, 80), f"Supply network recovery  /  {number}", fontsize=22)
                page.insert_text((50, 120), "A simulated disruption scenario. " * 2, fontsize=12)
                page = translation.new_page()
                page.insert_text((50, 80), f"供应网络恢复  /  {number}", fontname="china-s", fontsize=22)
                page.insert_text((50, 120), "模拟中断情景。", fontname="china-s", fontsize=12)
            source = original.tobytes()
            (root / "pdfs/57.pdf").write_bytes(source)
            translation.save(folder / "translation.pdf")
        digest = hashlib.sha256(source).hexdigest()
        conn.execute("UPDATE papers SET sha256=?, byte_size=?, page_count=3 WHERE id=57", (digest, len(source)))
        conn.execute("""INSERT INTO tex_tasks(paper_id,source_sha256,plan_json,published_version)
                        VALUES(57,?, '{"items":[]}', ?)""", (digest, version))
        research.publish(conn, {}, {"rows": [{"path": p} for p in [
            ["运营管理", "供应链网络", "网络稳定性"], ["运营管理", "供应链网络", "风险传播"],
            ["经济学", "产业组织", "市场结构"], ["统计学", "计量方法", "因果推断"]]]})
        for i, title in enumerate(["物流中断与产能恢复", "自然实验中的稳健性检验", "产业链关联与冲击传播",
                                   "市场集中度与研发支出", "供应商网络中的风险分散"]):
            conn.execute("UPDATE papers SET title_zh=?,year=? WHERE id=?", (title, 2025-i, 57-i))
    if program := os.environ.get("QA_WORKBENCH_EXE"):
        import json
        import subprocess

        profile_dir = work / "qa-profile"
        profile_dir.mkdir()
        (profile_dir/"profile.json").write_text(json.dumps({"library":str(root)}), encoding="utf8")
        raise SystemExit(subprocess.call([program, "--profile", str(profile_dir)]))
    profile = MemoryProfile(work)
    profile.update(library=str(root))
    desktop_server.DesktopProfile = lambda _: profile
    sys.argv[1:] = ["--profile", str(work)]
    desktop_entry.main()
