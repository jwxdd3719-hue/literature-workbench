"""Run synthetic suites or opt into local PDF fixtures. Block external sockets even if a test forgets its transport."""
import os
import sys
from pathlib import Path

fixture = "tmp/missing-fixture.pdf"
if "--with-local-fixtures" in sys.argv:
    sys.argv.remove("--with-local-fixtures")
    fixture = "tmp/pdfs/chiong-qi-stability-of-procurement-networks.pdf"
os.environ.update(WORKBENCH_PROCUREMENT_PDF=str(Path(__file__).resolve().parents[1] / fixture),
                  MODEL_API_KEY="", MODEL_BASE_URL="", CROSSREF_MAILTO="", CROSSREF_ENABLED="false")
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
def guard(event,args):
    allowed={"127.0.0.1","::1","localhost",None}
    if event=="socket.getaddrinfo" and args[0] not in allowed:
        raise PermissionError("offline DNS")
    if event=="socket.connect" and args[1][0] not in allowed:
        raise PermissionError("offline")
sys.addaudithook(guard)

import json
from datetime import datetime
from uuid import uuid4
from app import translation_trace as trace
import pytest

root = Path(__file__).resolve().parents[1] / "tmp" / "RC10"
audit = Path(os.environ.get("RC9_RUN",root / uuid4().hex))
audit.mkdir(parents=True, exist_ok=True)
os.environ["RC9_RUN"] = str(audit)
trace.folder = lambda settings: audit
with (audit / "start.jsonl").open("x",encoding="utf8") as log:
    log.write(json.dumps(dict(event="start", time=datetime.now().astimezone().isoformat(), run=audit.name,
                              build=trace.build_id()))+"\n")
print("Offline audit",audit,flush=True)
code=pytest.main([*sys.argv[1:], "--junitxml="+str(audit/"results.xml")])
with (audit / "start.jsonl").open("a",encoding="utf8") as log:
    log.write(json.dumps(dict(event="finish", time=datetime.now().astimezone().isoformat(), exit=int(code)))+"\n")
(audit/"摘要.md").write_text(f"# 离线测试 {audit.name}\n退出码 {int(code)}。详见 results.xml 与 test.log。",encoding="utf8")
raise SystemExit(code)
