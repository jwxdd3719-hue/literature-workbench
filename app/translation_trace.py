"""Metadata-only SQLite journal. Files are replaceable projections of committed events."""
import json
import os
import re
from datetime import datetime
from functools import lru_cache
from uuid import uuid4

from .db import connect, dump, fetch_all, fetch_one, scalar, execute_once, column
from .desktop_backup import release


@lru_cache(maxsize=1)
def build_id():
    value = release()["build"]
    if value=="source":
        from scripts.verify_preview import identity
        return identity()["build"]
    return value


def recover(db):
    for row in fetch_all(db, """SELECT * FROM translation_events WHERE seq IN
            (SELECT max(seq) FROM translation_events GROUP BY run) AND kind NOT IN ('finish','interrupted')"""):
        last = json.loads(row["payload"])
        payload = dict(time=datetime.now().astimezone().isoformat(), state="paused", error="TEX_INTERRUPTED",
                       batch=last["batch"], attempt=last["attempt"], request=last["request"], result="中断，核对回执后继续")
        db.execute("INSERT INTO translation_events(run,task,operation,kind,payload) VALUES(?,?,?,'interrupted',?)",
                   (row["run"],row["task"],row["operation"],dump(payload)))
    return column(db, "SELECT run FROM translation_pending")


def folder(settings):
    return settings.diagnostics_dir or settings.data_dir / "diagnostics" / "translation"


def safe(value):
    return value if re.fullmatch(r"[\w./:-]{1,100}", value or "", re.ASCII) and "sk-" not in value else None


def rows(db, run):
    return [dict(json.loads(r["payload"]), seq=r["seq"], event=r["kind"], run=run,
                 task=r["task"], operation=r["operation"])
            for r in db.execute("SELECT * FROM translation_events WHERE run=? ORDER BY seq", (run,))]


def summary(events):
    first, last = events[0], events[-1]
    issues = [e for e in events if e["event"] == "segment" and e["hits"]]
    receipts = [e for e in events if e["event"] == "receipt"]
    cancelled = {e["request"] for e in events if e["event"]=="not_sent"}
    sent = {i for e in events if e["event"]=="intent" and e["request"] not in cancelled for i in e["ids"]}
    success = {e["id"] for e in events if e["event"] == "segment" and e["saved"]}
    first_error = next((e["seq"] for e in events if e.get("hits") or e.get("error") or e.get("extra") or e.get("missing")), "无")
    lines = [f"# 翻译记录 {first['run']}", f"任务 {first['task']} · 操作 {first['operation']} · {first['time']}",
             f"本次登记 {len(sent)} 段，保存 {len(success)} 段，异常 {len(set(e['id'] for e in issues))} 段。",
             f"首个异常事件 {first_error} · 最终状态 {last.get('state', last['event'])} · {last.get('error') or '无错误'}",
             f"本轮统计 {last.get('progress', '待汇总')}，剩余范围 {last.get('remaining', '待汇总')}",
             "用量以回执为准，结果未知可能已计费。未留存正文，语义准确性待核验。"]
    if first.get("action") in ("understanding","final_review"):
        label = "全文终审" if first["action"]=="final_review" else "论文理解"
        lines[2] = f"{label} · 登记 {len(sent)} 段 · 发送登记 {sum(e['event']=='dispatch' for e in events)} 次 · 回执事件 {len(receipts)} 条。"
    if first.get("id"):
        lines.append("人工校订段落 "+first["id"])
    for e in events:
        if e["event"] in ("precheck","dispatch","coverage","decision"):
            lines.append("- "+dump({k:v for k,v in e.items() if k not in ("run","time","ids")}))
    for e in receipts:
        lines.append(f"- 请求 {e['request']} · {e['source']} · 输入 {e['input']} / 输出 {e['output']} / 思考 {e.get('reasoning')} · 耗时 {e.get('ms')} ms · {e['finish']}")
    lines.extend(["", "## 逐段异常（按出现顺序）", "|事件|请求|页|全文序号|批内序号|ID|原因|",
                  "|---|---|---|---|---|---|---|"])
    for e in issues:
        lines.append(f"|{e['seq']}|{e['request']}|{e['page']}|{e['ordinal']}|{e['index']}|{e['id']}|{','.join(e['hits'])}|")
    return "\n\n".join(lines[:5]) + "\n" + "\n".join(lines[5:]) + "\n"


def project(settings, run):
    with connect(settings.data_dir) as db:
        events = rows(db, run)
    path = folder(settings) / run
    path.mkdir(parents=True, exist_ok=True)
    for name, data in (("events.jsonl", "".join(dump(e)+"\n" for e in events)), ("摘要.md", summary(events))):
        tmp = path / (uuid4().hex + ".tmp")
        with tmp.open("w", encoding="utf-8") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        tmp.replace(path / name)
        if (path / name).read_text(encoding="utf-8") != data:
            raise OSError("trace verification")
    execute_once(settings.data_dir, "DELETE FROM translation_pending WHERE run=? AND seq=?", (run, events[-1]["seq"]))


def local_change(db, tid, op, action, item=None):
    """Record a manual change even when no worker is dispatched."""
    run = uuid4().hex
    previous = fetch_one(db, "SELECT run FROM translation_events WHERE task=? ORDER BY seq DESC LIMIT 1",(tid,))
    payload = dict(time=datetime.now().astimezone().isoformat(),batch=0,attempt=0,request=0,build=build_id(),
                   previous=previous[0] if previous else None, action=action, id=item)
    for kind,data in (("start",payload),("finish",dict(payload, state=action, **progress(db,op)))):
        db.execute("INSERT INTO translation_events(run,task,operation,kind,payload) VALUES(?,?,?,?,?)",
                   (run,tid,op,kind,dump(data)))
    return run


def progress(db, op):
    remaining = json.loads(scalar(db, "SELECT remaining_json FROM tex_operations WHERE id=?", (op,)))
    sent = {i for r in db.execute("SELECT scope_json FROM tex_usage WHERE operation_id=?", (op,)) for i in json.loads(r[0])}
    return dict(remaining=remaining, progress=dict(已登记=len(sent), 已保存=len(sent-set(remaining)),
                待核查=len(sent.intersection(remaining)), 未发送=len(set(remaining)-sent)))


class Trace:
    def __init__(self, settings, task, operation):
        self.settings = settings
        self.run = uuid4().hex
        self.task, self.op = task["id"], operation["id"]
        self.batch = self.request = self.attempt = 0
        items = [i for i in json.loads(task["plan_json"])["items"] if i["translate"]]
        self.ordinals = {i["id"]: n for n,i in enumerate(items, 1)}
        with connect(settings.data_dir) as db:
            prev = fetch_one(db, "SELECT run FROM translation_events WHERE task=? ORDER BY seq DESC LIMIT 1", (self.task,))
            self.add(db, "start", previous=prev[0] if prev else None, build=build_id(),
                     action=operation["kind"], mode=operation["recovery_mode"], prompt="RC10.1", rules="RC10.2", **progress(db, self.op))

    def add(self, db, event, **data):
        payload = dict(time=datetime.now().astimezone().isoformat(), batch=self.batch,
                       request=self.request, attempt=self.attempt, **data)
        db.execute("INSERT INTO translation_events(run,task,operation,kind,payload) VALUES(?,?,?,?,?)",
                   (self.run, self.task, self.op, event, dump(payload)))

    def flush(self):
        project(self.settings, self.run)

    def segment(self, db, item, index, count, hits, metrics=None, saved=False):
        self.add(db, "segment", rules="RC10.2", id=item["id"], page=item["page"], ordinal=self.ordinals.get(item["id"]),
                 chapter=item.get("chapter"), index=index, returned=count, hits=hits, saved=bool(saved),
                 checks=metrics or "未检查", parse="缺段" if count==0 else "未检查" if count is None else
                 "结构异常" if any(h in hits for h in ("SCHEMA","DUPLICATE","ORDER","EXTRA_ID")) else "已解析",
                 next="核查后修复" if hits else "保留")
