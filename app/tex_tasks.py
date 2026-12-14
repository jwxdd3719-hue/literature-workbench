"""Persistent TeX jobs, paragraph revisions and published artifact pointers."""

import json
import hashlib
import subprocess
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, Field, field_validator

from . import library, tex_planning, translation_trace
from .db import connect, dump, fetch_all, fetch_one, scalar, column, fetch_dicts
from .errors import RequestError, invalid_if, reject_if
from .imports import run_pdf
from .tex_usage import MODEL_PHASES, usage_rows, usage_summary
from .model_client import ModelError, model_error_data
from .model_connections import ModelBinding
from .pdf import tex_quality, tex_writer
from .pdf.document import PdfError


PROTECTED_ORIGINS = ("manual", "restored", "legacy_edit")
BUSY = {"queued", "running", "pausing"}
FILES = {"draft": "source.zip", "source": "source.zip", "log": "compile.log", "pdf": "translation.pdf"}
BLOCKING_ISSUES = {"REPEATED_BODY", "MISSING_TRANSLATION", "INVALID_FRAGMENT", "ASSET_MISSING",
                   "DUPLICATE_PARAGRAPH", "UNKNOWN_PARAGRAPH", "COMPILE_FAILED"} | tex_quality.BLOCKING_PDF_ISSUES
ERRORS = {
    "FINAL_PROTOCOL":"全文响应覆盖或格式错误。保留初译，不自动重发。",
    "FINAL_CAPACITY":"容量不足或原文缺失，未发送。请重新预检。",
    "FINAL_PENDING":"终审等待人工确认，请打开终审结果。",
    "TASK_CHANGED":"快照或授权已变化，请核对后重新确认。",
    "TEX_TRACE_FAILED": "运行日志写入失败。请检查磁盘空间及权限，核对已保存范围后再继续。",
    "MODEL_ORDER": "段落顺序异常，请核对后分批继续。",
    "RETRANSLATION_QUALITY_FAILED": "新版未通过成品检查，已保留原译文。",
    "RETRANSLATION_FAILED": "本轮未能生成完整译文，已保留原有版本。",
    "TEX_PREFLIGHT_FAILED": "XeLaTeX 环境检查失败。请查看编译日志后重试。",
    "TEX_COMPILE_FAILED": "XeLaTeX 编译失败。请查看编译日志，修订后重试。",
    "TEX_PROCESS_FAILED": "TeX 处理失败。可继续处理已保存的段落。",
    "TEX_COST_LIMIT": "旧任务已触及费用上限。确认继续翻译后将取消上限。",
    "TEX_INTERRUPTED": "任务上次被中断。继续时会保留已保存的段落。",
    "TEX_ISSUES_PENDING": "请修复成品检查问题、补齐漏段并确认疑点后发布。",
    "MODEL_REBIND_REQUIRED": "绑定的 API 连接或版本缺少凭据，请重新绑定。",
    "MODEL_OUTPUT_INVALID": "有段落缺失或未通过校验。请选择范围补译或校订。",
}


class WholeOptions(BaseModel):
    checked_layout: str | None = Field(default=None, pattern="^[a-f0-9]{64}$")
    auto_style: bool = False
    limits: dict[Literal["context","output","body","timeout"],int] = Field(default_factory=dict)

    @field_validator("limits")
    @classmethod
    def valid(cls,value):
        invalid_if(any(v<=0 or v>10**9 for v in value.values()) or value.get("timeout",1)>86400)
        return value


class Command(WholeOptions):
    decision: Literal["accept","keep","manual"] | None = None
    retain_once: bool = False
    action: Literal["final_review","decide","assemble","recheck","insight","repair_stage", "skip_stage", "edit_stage", "start", "pause", "resume", "retry", "rebind", "review", "edit", "restore",
                    "confirm", "compile", "publish", "budget", "fill", "sample", "discard", "switch"]
    version: str | None = None
    operation_id: int | None = Field(default=None,ge=1)
    quote: str | None = None
    generation: int | None = Field(default=None, ge=0)
    translation: ModelBinding | None = None
    review: ModelBinding | None = None
    binding: ModelBinding | None = None
    phase: Literal["translation", "review"] = "translation"
    ids: list[str] | None = Field(default=None, max_length=6000)
    tex: str | None = Field(default=None, max_length=48000)
    revision: int | None = Field(default=None, ge=0)
    restore_revision: int | None = Field(default=None, ge=1)
    issue_id: int | None = Field(default=None, ge=1)
    deep: bool = False
    input_rate: float | None = Field(default=None, ge=0, le=1_000_000, allow_inf_nan=False)
    output_rate: float | None = Field(default=None, ge=0, le=1_000_000, allow_inf_nan=False)
    cost_limit: float | None = Field(default=None, gt=0, le=10_000_000, allow_inf_nan=False)


def binding_json(binding):
    return dump(binding.model_dump()) if binding else None


def read_binding(value):
    return ModelBinding.model_validate_json(value) if value else None


def task_bindings(task):
    return {phase: read_binding(task[phase + "_binding"]) for phase in ("translation", "review")}


def resolve(catalog, binding, settings):
    if binding is None: raise ModelError("MODEL_REBIND_REQUIRED")
    return catalog.resolve(binding, settings)


def require_binding(catalog, binding, settings):
    try:
        return resolve(catalog, binding, settings)
    except ModelError as error:
        raise RequestError(409, error.code, ERRORS["MODEL_REBIND_REQUIRED"]) from None


def default_bindings(catalog, selection):
    try:
        return catalog.bindings(selection.translation, selection.review)
    except ModelError as error:
        raise RequestError(409, error.code, ERRORS["MODEL_REBIND_REQUIRED"]) from None


def task_row(db, paper_id, required=True):
    task = fetch_one(db, "SELECT * FROM tex_tasks WHERE paper_id=?", (paper_id,))
    reject_if(not task and required, 404, "TEX_TASK_NOT_FOUND", "请先生成 TeX 阅读顺序预览。")
    return task


def preview(root, paper_id, timeout=120):
    with connect(root) as db:
        if task_row(db, paper_id, False): return
    paper, path = library.pdf_location(root, paper_id)
    reject_if(paper["version_state"] != "ready", 409, "VERSION_UNAVAILABLE", "请先确认论文版本。")
    temporary = root / "staging" / (uuid4().hex + ".json")
    try:
        run_pdf("tex-plan", path, temporary, timeout)
        plan = json.loads(temporary.read_text(encoding="utf-8"))["data"]
    except (OSError, ValueError, KeyError, PdfError, subprocess.SubprocessError) as error:
        raise RequestError(422, "TEX_SOURCE_UNAVAILABLE", "无法生成原文段落预览，请检查原 PDF。") from error
    finally:
        temporary.unlink(missing_ok=True)
    reject_if(not plan["items"], 422, "NO_BODY_UNITS", "本机解析未找到可用的原文段落。")
    with connect(root, transaction="immediate") as db:
        if task_row(db, paper_id, False): return
        task_id = db.execute("INSERT INTO tex_tasks(paper_id,source_sha256,plan_json) VALUES(?,?,?)",
                             (paper_id, paper["sha256"], dump(plan))).lastrowid
        db.executemany("INSERT INTO tex_items(task_id,item_id,ordinal,status) VALUES(?,?,?,?)", (
            (task_id, item["id"], ordinal, "missing" if item["translate"] else "original")
            for ordinal, item in enumerate(plan["items"])
        ))
        for item, tex, old in tex_planning.legacy_matches(db, paper_id, plan["items"]):
            origin = "legacy_edit" if old["revision_id"] else "legacy_translation"
            save_revision(db, task_id, item["id"], tex, origin, old_unit=old["id"], old_revision=old["revision_id"])
            if old["state"] == "needs_review" and not old["revision_id"]:
                save_issue(db, task_id, "legacy", item["id"], "TEX_LEGACY_REVIEW", item["page"],
                           "旧版译文标有待核对，请对照原文。")


def save_revision(db, task_id, item_id, tex, origin, binding=None, old_unit=None, old_revision=None):
    status = "edited" if origin in {"manual", "restored"} else "reused" if origin.startswith("legacy") else "translated"
    revision = scalar(db, """UPDATE tex_items SET revision=revision+1,status=? WHERE task_id=? AND item_id=?
                             RETURNING revision""", (status, task_id, item_id))
    db.execute("""INSERT INTO tex_revisions(task_id,item_id,revision,tex,origin,binding_json,old_unit_id,old_revision_id)
                  VALUES(?,?,?,?,?,?,?,?)""", (task_id, item_id, revision, tex, origin, binding, old_unit, old_revision))
    db.execute("DELETE FROM tex_partial_fragments WHERE task_id=? AND item_id=?", (task_id, item_id))
    db.execute("UPDATE tex_issues SET confirmed=0 WHERE task_id=? AND item_id=?", (task_id, item_id))
    return revision


def save_issue(db, task_id, origin, item_id, code, page, message):
    db.execute("""INSERT INTO tex_issues(task_id,item_id,origin,code,page,message) VALUES(?,?,?,?,?,?)
                  ON CONFLICT(task_id,item_id,origin,code) DO UPDATE SET active=1,page=excluded.page,
                  confirmed=CASE WHEN tex_issues.message=excluded.message THEN tex_issues.confirmed ELSE 0 END,
                  message=excluded.message""", (task_id, item_id or "", origin, code, page, message))


def confirmable(issue):
    return issue["origin"] != "request" and issue["code"] not in BLOCKING_ISSUES


def issue_rows(db, task_id):
    return [dict(row) | {"item_id": row["item_id"] or None, "confirmed": bool(row["confirmed"]),
                         "confirmable": confirmable(row)}
            for row in db.execute("""SELECT id,item_id,origin,code,page,message,confirmed FROM tex_issues
                                     WHERE task_id=? AND active=1 ORDER BY confirmed,page,id""", (task_id,))]


def fragment_rows(db, task_id):
    return {row["item_id"]: row for row in db.execute(
        """SELECT t.item_id,t.status,t.revision,r.tex,r.origin FROM tex_items t LEFT JOIN tex_revisions r
           ON r.task_id=t.task_id AND r.item_id=t.item_id AND r.revision=t.revision WHERE t.task_id=?""", (task_id,))}


def unavailable(catalog, binding, settings):
    try:
        resolve(catalog, binding, settings)
        return False
    except ModelError:
        return True


def missing_bindings(task, catalog, settings):
    return [phase for phase, binding in task_bindings(task).items() if binding and unavailable(catalog, binding, settings)]


def unavailable_operations(db, task_id, catalog, settings):
    rows = db.execute("""SELECT id,kind,override_binding,remaining_json FROM tex_operations
        WHERE task_id=? AND state IN ('queued','selected') AND override_binding IS NOT NULL""", (task_id,))
    return [dict(id=row["id"], kind=row["kind"], ids=json.loads(row["remaining_json"]), binding=binding)
            for row in rows if unavailable(catalog, binding := read_binding(row["override_binding"]), settings)]


def item_status(item, saved):
    fields = {key: saved[key] for key in ("status", "revision", "tex")}
    fields["protected_edit"] = saved["origin"] in PROTECTED_ORIGINS
    if item["kind"] == "formula" and not saved["tex"]:
        fields["generated_tex"] = tex_writer.formula_expression(item)
    return item | fields


def artifact_path(root, task, name):
    version = task["published_version" if name in {"pdf", "source"} else "draft_version"]
    folder = root / "tex-artifacts" / str(task["id"])
    if name == "log" and task["error_code"] == "TEX_PREFLIGHT_FAILED":
        path = folder / "preflight.log"
    elif version:
        path = folder / version / FILES[name]
    else:
        return None
    return path if path.is_file() and path.resolve().is_relative_to(folder.resolve()) else None


def current_operation(db, task_id):
    return fetch_one(db, """SELECT kind FROM tex_operations WHERE task_id=?
                         AND state IN ('queued','running','selected','local')
                         ORDER BY CASE state WHEN 'running' THEN 0 WHEN 'queued' THEN 2 ELSE 1 END,id LIMIT 1""",
                      (task_id,))


def task_error(code):
    if code:
        return {"code": code, "message": ERRORS.get(code) or
                (model_error_data(code) or {}).get("message", "任务暂时无法继续。")}


def explain_error(db, task_id, code):
    error = task_error(code)
    if code=="FINAL_CAPACITY":
        record=fetch_one(db, "SELECT payload FROM translation_events WHERE task=? AND kind='precheck' ORDER BY seq DESC LIMIT 1",(task_id,))
        if record:
            return dict(code=code,message="；".join(json.loads(record[0])["blocked"])+"。没有发送，请更换连接或核对原文。")
    if code and fetch_one(db, "SELECT 1 FROM whole_runs WHERE task=? AND failure=? AND op=(SELECT max(id) FROM tex_operations WHERE task_id=?)",(task_id,code,task_id)):
        return dict(code=code,message={"MODEL_LENGTH":"整篇响应截断","MODEL_TIMEOUT":"超时，结果未知，请核对账单","MODEL_OUTPUT_INVALID":"整篇响应格式异常"}.get(code,error["message"])+"。已保存的译文保留，不会自动重发。")
    if code not in {"RETRANSLATION_FAILED", "MODEL_OUTPUT_INVALID"}: return error
    # Old versions recorded the real failure on the request, not the task.
    last = fetch_one(db, """SELECT finish_reason,error_code FROM tex_usage
                         WHERE task_id=? ORDER BY id DESC LIMIT 1""", (task_id,))
    if not last: return error
    if last["finish_reason"] == "length":
        cause = "模型达到输出长度上限，返回内容被截断。"
    elif code == "RETRANSLATION_FAILED" and last["error_code"] != "MODEL_OUTPUT_INVALID":
        cause = (model_error_data(last["error_code"]) or {}).get("message")
    else:
        cause = None
    if cause:
        error["message"] = cause + ("已保留原译文。" if code == "RETRANSLATION_FAILED" else "")
    return error


PAID_ACTIONS = {"repair_stage", "skip_stage", "start", "generate", "regenerate", "sample", "fill", "resume", "review", "retry"}


def next_submission(task, catalog, action=None):
    """Project the next confirmation without editing queued work or historical usage."""
    if (action not in {"resume","repair_stage","skip_stage"} and task["state"] not in BUSY and
            (action or task["state"] not in {"paused", "needs_rebind"}) and hasattr(catalog, "preference")):
        binding = catalog.preference("translation")
        if not binding and hasattr(catalog, "role_choices"):
            fallback = catalog.snapshot("translation", catalog.role_choices()["translation"])
            saved = read_binding(task["translation_binding"])
            compatible = not saved or (fallback and saved.identity() == fallback.identity())
            if fallback and compatible and (fallback.reasoning_effort is not None or (saved and saved.reasoning_effort)):
                binding = fallback
        if binding:
            binding = catalog.snapshot("translation", binding)
            value = binding_json(binding)
            return dict(task, translation_binding=value, review_binding=value, preferred=True)
    return dict(task)


def task_controls(db, task, catalog, settings):
    """Resolve actionable state without parsing the document or loading usage history."""
    task = next_submission(task, catalog)
    task_id, state, error = task["id"], task["state"], task["error_code"]
    work = current_operation(db, task_id) if state != "published" else None
    actions = []
    if state in {"queued", "running"}:
        actions.append("pause")
    elif work and state not in BUSY and task["version_state"] == "ready":
        bindings = task_bindings(task)
        pending = db.execute("""SELECT DISTINCT kind,override_binding FROM tex_operations
                                WHERE task_id=? AND state IN ('queued','selected')""", (task_id,))
        required = (read_binding(override) if override and not task.get("preferred")
                    else bindings["review" if kind == "review" else "translation"]
                    for kind, override in pending if kind in MODEL_PHASES)
        if any(unavailable(catalog, binding, settings) for binding in required):
            state, error = "needs_rebind", "MODEL_REBIND_REQUIRED"
        elif state in {"paused", "needs_rebind"}:
            if state == "needs_rebind":
                state, error = "paused", None
            actions.append("resume")
    return task, work, state, error, actions


def activity(db,tid,work):
    if work and work["kind"] in ("final_review","understanding"):
        import time
        r = fetch_one(db, """SELECT w.state,started FROM whole_runs w JOIN tex_operations o ON o.id=w.op WHERE task=? AND kind=? ORDER BY op DESC LIMIT 1""",(tid,work["kind"]))
        if r:
            if r[0]=="waiting":
                return ("正在全文终审" if work["kind"]=="final_review" else "理解论文与整理术语")+f" · 已发送 1/1 · {max(0,int(time.time()-r[1]))} 秒"
            if r[0]=="checking": return "正在校验响应"
            return "正在整合全文" if work["kind"]=="final_review" else "正在理解论文"
    if work and work["kind"] in ("translation","retry"):
        r=fetch_one(db, """SELECT payload FROM translation_events WHERE task=? AND kind='intent'
                        AND operation IN (SELECT id FROM tex_operations WHERE task_id=? AND state='running')
                        ORDER BY seq DESC LIMIT 1""",(tid,tid))
        if r and json.loads(r[0]).get("chapter") is not None:
            chapter=json.loads(r[0])["chapter"]
            return f"正在翻译第 {chapter} 章" if chapter else "正在翻译篇首"
    if not work and fetch_one(db, "SELECT 1 FROM whole_runs WHERE task=? AND state='pending' AND op=(SELECT max(op) FROM whole_runs WHERE task=?)",(tid,tid)):
        return "等待人工确认"


def summary(db, task, catalog, settings):
    saved_binding = read_binding(task["translation_binding"])
    task, work, state, error, actions = task_controls(db, task, catalog, settings)
    task_id = task["id"]
    # The plan flags distinguish editable original formulas from translated segments.
    # Aggregate in SQLite without returning the plan or any revision text.
    staged = staged_info(db, task_id)
    if staged:
        total, saved = len(staged), sum(row["tex"] is not None for row in staged.values())
    else:
        total, saved = fetch_one(db, """
            SELECT count(*), count(CASE WHEN i.revision>0 THEN 1 END)
            FROM tex_tasks t,json_each(t.plan_json,'$.items') p
            JOIN tex_items i ON i.task_id=t.id AND i.item_id=(p.value->>'id')
            WHERE t.id=? AND p.value->>'translate'=1""", (task_id,))
    unconfirmed = scalar(db, """SELECT count(*) FROM tex_issues
                                WHERE task_id=? AND active=1 AND confirmed=0""", (task_id,))
    recovery = recovery_info(db, task_id, staged)
    binding = read_binding(task["translation_binding"])
    recovery["binding"] = saved_binding.model_dump() if saved_binding else None
    if work and work["kind"] in ("understanding","final_review"):
        selected = fetch_one(db, """SELECT contract FROM whole_runs w JOIN tex_operations o ON w.op=o.id
                                 WHERE w.task=? AND o.kind=? ORDER BY op DESC LIMIT 1""",(task_id,work["kind"]))
        if selected:
            recovery["binding"] = json.loads(selected[0])["stage"]["binding"]
    if binding and not work and total>saved and state not in BUSY:
        items = json.loads(scalar(db, "SELECT plan_json FROM tex_tasks WHERE id=?",(task_id,)))["items"]
        missing = {r[0] for r in db.execute("SELECT item_id FROM tex_items WHERE task_id=? AND revision=0",(task_id,))}
        recovery["sample_count"] = len(sample(db,task_id,[i for i in items if i["translate"] and i["id"] in missing],binding))
    return {**recovery, "activity":activity(db,task_id,work), "state": state, "stage": work["kind"] if work else None, "actions": actions,
            "progress": {"done": saved, "total": total, "unit": "segments"} if total else None,
            "unconfirmed": unconfirmed, "error": explain_error(db, task_id, error)}


def review_sample(db, task, plan, saved):
    """Select risk paragraphs plus two ordinary paragraphs per chapter, in PDF order."""
    import re
    from collections import Counter
    tid = task["id"]
    repaired = {r[0] for r in db.execute("""SELECT DISTINCT s.value FROM tex_usage u,json_each(u.scope_json) s
        WHERE u.task_id=? AND (u.error_code IS NOT NULL OR u.phase='retry')""", (tid,))}
    sections = {i["chapter"] for i in plan["items"] if i["kind"] in {"heading","section"}
                and re.search(r"abstract|results?|findings?|conclusions?|discussion",i["source"],re.I)}
    terms = [tuple(r) for r in db.execute("SELECT term_en,term_zh FROM paper_terms WHERE paper_id=?", (task["paper_id"],))]
    risks = {}
    ordinary = Counter()
    for item in plan["items"]:
        if not item["translate"]: continue
        key = item["id"]
        reasons = []
        if item["chapter"] in sections or item["kind"] in ("abstract","title"):
            reasons.append("关键论断")
        if key in repaired or saved[key]["origin"] in PROTECTED_ORIGINS:
            reasons.append("异常或修订")
        if re.search(r"\b(no|not|may|might|could|significant\w*|caus\w+|associat\w+|correlat\w+|increas\w+|decreas\w+|if|unless|higher|lower)\b",item["source"],re.I):
            reasons.append("方向、限定与证据强度")
        if item.get("markers") or re.search(r"\d",item["source"]):
            reasons.append("数值、公式与引用")
        if any(en and en.casefold() in item["source"].casefold() and zh not in (saved[key]["tex"] or "") for en,zh in terms):
            reasons.append("术语表差异")
        if not reasons and item["kind"] in ("body","paragraph") and ordinary[item["chapter"]]<2:
            ordinary[item["chapter"]] += 1
            reasons.append("章内固定抽样")
        if reasons:
            risks[key] = reasons
    return risks


def status(root, paper_id, catalog, settings):
    from . import tex_final_review as whole
    with connect(root) as db:
        if not (task := task_row(db, paper_id, False)):
            return None
        task = next_submission(task, catalog)
        work = current_operation(db, task["id"])
        plan = json.loads(task["plan_json"])
        saved = fragment_rows(db, task["id"])
        errors = task["error_code"]
        staged = staged_info(db,task["id"])
        runs = column(db, "SELECT run FROM translation_events WHERE task=? AND kind='start' ORDER BY seq DESC", (task["id"],))
        issues = issue_rows(db, task["id"])
        regeneration = dict(total=len(staged), done=sum(v["tex"] is not None for v in staged.values())) if staged else None
        missing = missing_bindings(task, catalog, settings)
        rows = usage_rows(db, task["id"])
        current_op = next(iter(staged.values()))["operation"] if staged else None
        current_rows = [r for r in rows if r["operation_id"]==current_op]
        audit = fetch_one(db, "SELECT id,rows_json FROM ref_versions WHERE paper_id=? ORDER BY id DESC LIMIT 1",
                           (paper_id,))
        version = audit["id"] if audit else None
        count = (sum(r["bibliography_source"]=="pdf" for r in json.loads(audit["rows_json"]))
                 if audit else len(plan["references"]))
        return {
            **recovery_info(db, task["id"], staged),
            "pending_review": whole.pending_review(db,task),
            "quality": ("存在阻断问题" if any(i["code"] in BLOCKING_ISSUES for i in issues) else
                        "待编译检查" if task["state"] not in ("compiled","published") else "成品检查通过"),
            "sample_ids": [i["id"] for i in sample(db,task["id"],[i for i in plan["items"] if i["translate"] and not saved[i["id"]]["revision"]],read_binding(task["translation_binding"]))] if task["translation_binding"] else [],
            "history": fetch_dicts(db, "SELECT version,created_at FROM translated_pdfs WHERE task_id=? ORDER BY created_at DESC", (task["id"],)),
            "readable": task["readable_version"] or task["draft_version"],
            "published": task["published_version"],
            "id": task["id"], "paper_id": paper_id,
            "can_start": not bool(task["started"]),
            "round_tokens": sum(r["total_tokens"] or 0 for r in current_rows if r["source"]=="api"),
            "round_unknown": sum(r["source"]=="unknown" for r in current_rows),
            "regenerating": regeneration,
            "state": "needs_rebind" if missing and task["state"] not in BUSY else task["state"],
            "activity":activity(db,task["id"],work),
            "stage": work["kind"] if work else None,
            "error": explain_error(db, task["id"], errors),
            "generation": generation(db, task["id"]),
            "sections": plan["sections"], "title": plan["title"], "authors": plan["authors"],
            "reference_count": count, "references_updated": version!=task["reference_version"],
            "semantic_review": review_sample(db,task,plan,saved),
            "runs": runs, "items": [dict(item_status(item, saved[item["id"]]), stage=staged.get(item["id"])) for item in plan["items"]],
            "issues": issues, "usage": usage_summary(rows), "requests": rows,
            "artifacts": {name: bool(artifact_path(root, task, name)) for name in FILES},
            "needs_rebind": missing,
            "binding_details": {phase: catalog.describe(binding, settings) for phase, binding in
                                task_bindings(task).items() if binding and hasattr(catalog, "describe")},
            "unavailable_operations": [] if task.get("preferred") else unavailable_operations(db, task["id"], catalog, settings),
        } | task_bindings(task) | {k: task[k] for k in ("input_rate", "output_rate", "cost_limit")}


def queue(db, task_id, kind, groups, binding=None, auto_review=False, state="queued"):
    db.executemany("""INSERT INTO tex_operations(task_id,kind,remaining_json,override_binding,auto_review,state)
                      VALUES(?,?,?,?,?,?)""",
                   ((task_id, kind, dump(ids), binding_json(binding), auto_review, state) for ids in groups))


def ensure_unlocked(items,records):
    if any(records[i["id"]]["origin"] in PROTECTED_ORIGINS for i in items):
        raise RequestError(409,"REVISION_CONFLICT","补译范围包含人工校订，请取消选择这些段落。")


def selection_groups(db, task, body, catalog, plan, subjects, *, settings=None, records=None):
    """Quote and dispatch must use the same scope, binding snapshot and grouping rules."""
    review = body.action == "review"
    selected = scope(plan if review else subjects, body.ids, required=not review)
    if not review:
        ensure_unlocked(selected, records if records is not None else fragment_rows(db, task["id"]))
    override = body.binding
    if override and hasattr(catalog, "snapshot"):
        override = catalog.snapshot("translation", override)
    model = override or read_binding(task["review_binding" if review else "translation_binding"])
    if settings is not None:
        require_binding(catalog, model, settings)
    groups = review_groups(db, task["id"], selected, body.deep, plan, records) if review else retry_groups(selected, model)
    return selected, override, model, groups


def retry_groups(selected, model):
    if model and tex_planning.chapter_mode(model):
        return [[item["id"] for item in selected]] if selected else []
    return list(tex_planning.request_groups(selected, target=tex_planning.INPUT_TARGET // 2))


def review_groups(db, task_id, items, deep=False, plan_items=None, saved=None):
    if saved is None:
        saved = fragment_rows(db, task_id)
    flags = {row["item_id"] for row in issue_rows(db, task_id) if not row["confirmed"]}
    material = review_material(items, saved, {item["id"] for item in items} if deep else flags, plan_items)
    targets = [item for item in items if item["id"] in material]
    return list(tex_planning.request_groups(targets, material))


def review_material(items, saved, targets, plan_items=None):
    by_id = {item["id"]: item for item in plan_items or items}
    translations = {ident: row["tex"] for ident, row in saved.items() if row["tex"]}
    fragments = {}
    for item in items:
        item_id = item["id"]
        if item_id in targets and (fragment := tex_writer.review_tex(
            item, translations.get(item_id), items=by_id, fragments=translations,
        )):
            fragments[item_id] = fragment
    return fragments


def set_budget(db, task_id, selection):
    previous = fetch_one(db, "SELECT input_rate,output_rate,cost_limit FROM tex_tasks WHERE id=?", (task_id,))
    rate_in, rate_out, budget = (
        getattr(selection, name) if name in selection.model_fields_set else previous[name]
        for name in ("input_rate", "output_rate", "cost_limit")
    )
    if budget is not None and (rate_in is None or rate_out is None):
        raise RequestError(422, "TEX_RATES_REQUIRED", "设置人民币费用上限时请同时填写输入及输出费率。")
    db.execute("UPDATE tex_tasks SET input_rate=?,output_rate=?,cost_limit=? WHERE id=?",
               (rate_in, rate_out, budget, task_id))


def scope(items, ids, required=False):
    if ids is None and not required:
        return items
    selected = set(ids or ())
    result = [item for item in items if item["id"] in selected]
    reject_if(len(result) != len(selected) or not result, 422, "TEX_SCOPE_REQUIRED", "请选择有效的原文段落。")
    return result


def edit(db, task_id, item, selection):
    current = scalar(db, "SELECT revision FROM tex_items WHERE task_id=? AND item_id=?",
                         (task_id, item["id"]))
    reject_if(current != selection.revision, 409, "REVISION_CONFLICT", "段落已更新，请刷新后再校订。")
    if selection.action == "restore":
        previous = fetch_one(db, "SELECT tex FROM tex_revisions WHERE task_id=? AND item_id=? AND revision=?",
                              (task_id, item["id"], selection.restore_revision))
        reject_if(previous is None, 404, "REVISION_NOT_FOUND", "找不到该段的校订版本。")
        text = previous["tex"]
    else:
        text = selection.tex or ""
    try:
        clean = tex_writer.validate_fragment(item, text)
    except ValueError as error:
        raise RequestError(422, "TEX_FRAGMENT_INVALID", str(error)) from None
    save_revision(db, task_id, item["id"], clean, "manual" if selection.action == "edit" else "restored")
    db.execute("UPDATE tex_issues SET active=0 WHERE task_id=? AND item_id=? AND origin='request'",
               (task_id, item["id"]))
    db.execute("UPDATE tex_tasks SET state=?,error_code=NULL WHERE id=?", ("paused" if current_operation(db,task_id) else "attention",task_id))


class TranslationRequest(WholeOptions):
    workflow: Literal["draft","full"] = "draft"
    retain_once: bool = False
    cost_limit: None = None  # Explicit null opts out of an old cap after confirmation.
    action: Literal["generate", "regenerate"]
    quote: str | None = None
    generation: int = Field(ge=0)
    fingerprint: str = Field(min_length=1, max_length=64)


def generation(db, task_id):
    return scalar(db, "SELECT coalesce(max(id),0) FROM tex_operations WHERE task_id=?", (task_id,))


def submit_translation(root, paper_id, body, catalog, settings, session=None):
    # Parsing a new plan is local; only this explicit submission may start paid work.
    with connect(root) as db:
        if library.find_paper(db, paper_id)["sha256"] != body.fingerprint:
            raise RequestError(409, "VERSION_UNAVAILABLE", "原文已更改，请重新打开论文。")
    preview(root, paper_id, timeout=settings.pdf_timeout)
    return command(root, paper_id, body, catalog, settings, session)


def retranslation_targets(db, task_id, items):
    protected = set(column(db, """SELECT i.item_id FROM tex_items i JOIN tex_revisions r USING(task_id,item_id,revision)
        WHERE task_id=? AND r.origin IN (?,?,?)""", (task_id, *PROTECTED_ORIGINS)))
    return [item for item in items if item["id"] not in protected]


def retranslate(db, task, translations, catalog, settings):
    task_id = task["id"]
    targets = retranslation_targets(db, task_id, translations)
    reject_if(not targets, 409, "NOTHING_TO_TRANSLATE", "没有需重译的段落，已保留全部人工校订。")
    if not (binding := read_binding(task["translation_binding"])):
        binding, review = default_bindings(catalog, Command(action="start"))
        db.execute("""UPDATE tex_tasks SET translation_binding=?,review_binding=coalesce(review_binding,?)
                      WHERE id=?""", (binding_json(binding), binding_json(review), task_id))
    require_binding(catalog, binding, settings)
    ids = [item["id"] for item in targets]
    operation = db.execute("""INSERT INTO tex_operations(task_id,kind,remaining_json)
                              VALUES(?,'retry',?)""", (task_id, dump(ids))).lastrowid
    compile_id = db.execute("""INSERT INTO tex_operations(task_id,kind,remaining_json)
                               VALUES(?,'compile','[]')""", (task_id,)).lastrowid
    db.executemany("""INSERT INTO retranslation_items(task_id,item_id,base_revision,operation_id,compile_id)
                      SELECT task_id,item_id,revision,?,? FROM tex_items WHERE task_id=? AND item_id=?""",
                   ((operation, compile_id, task_id, item) for item in ids))
    if scalar(db,
        "SELECT count(*) FROM retranslation_items WHERE task_id=?", (task_id,)) != len(targets):
        raise RequestError(409, "TEX_SCOPE_REQUIRED", "段落清单已变更，请检查后台任务。")
    db.execute("""DELETE FROM tex_partial_fragments WHERE task_id=? AND item_id IN
                  (SELECT item_id FROM retranslation_items WHERE task_id=?)""", (task_id, task_id))
    db.execute("UPDATE tex_tasks SET started=1,hold_queue=0 WHERE id=?", (task_id,))


def command(root, paper_id, selection, catalog, settings, session=None):
    from . import tex_final_review as whole
    if selection.action in ("final_review","decide","assemble","recheck","insight"):
        return whole.control(root,paper_id,selection,catalog,settings,session)
    with connect(root, transaction="immediate") as db:
        task = task_row(db, paper_id)
        task_id, action = task["id"], selection.action
        paid = action in PAID_ACTIONS
        if paid:
            task = next_submission(task, catalog, action)
        preview = quotation(db, root, task, selection, catalog, session) if selection.quote else None
        reject_if(preview and selection.quote != preview["quote"], 409, "TASK_CHANGED", "文献库、模型、范围或修订已变化，请重新确认。")
        items = json.loads(task["plan_json"])["items"]
        translations = [item for item in items if item["translate"]]
        if paid:
            db.execute("UPDATE tex_tasks SET retain_once=? WHERE id=?", (bool(selection.retain_once and preview),task_id))
            paper = library.find_paper(db,paper_id)
            if paper["sha256"] != task["source_sha256"] or paper["version_state"]!="ready":
                raise RequestError(409,"VERSION_UNAVAILABLE","原 PDF 版本已改变。")
        workflow = getattr(selection,"workflow",None)=="full"
        if workflow:
            whole.require(preview and all(s["calls"] for s in preview["stages"]),"请先核对全文容量。")
        if action == "pause":
            whole.cancel_pending(db,task_id)
            if (new_state := {"queued": "paused", "running": "pausing"}.get(task["state"])):
                db.execute("UPDATE tex_tasks SET state=? WHERE id=?", (new_state, task_id))
            return
        reject_if(task["state"] in BUSY, 409, "TEX_BUSY", "当前请求完成或暂停后可编辑任务。")
        reject_if(paid and task.get("preferred") and not preview, 409, "TASK_CHANGED", "请确认所选翻译模型及费用后再提交。")
        if paid and task.get("preferred") and preview["models"]:
            chosen = read_binding(task["translation_binding"])
            if action == "start" and not selection.translation:
                selection = selection.model_copy(update={"translation": chosen})
            if action not in {"start", "generate"}:
                require_binding(catalog, chosen, settings)
                db.execute("UPDATE tex_tasks SET translation_binding=?,review_binding=? WHERE id=?",
                           (binding_json(chosen), binding_json(chosen), task_id))
        if (paid and preview and "cost_limit" in selection.model_fields_set
                and selection.cost_limit is None and action != "review"):
            db.execute("UPDATE tex_tasks SET cost_limit=NULL WHERE id=?", (task_id,))
        if isinstance(selection, TranslationRequest):
            if (task["source_sha256"] != selection.fingerprint
                    or generation(db, task_id) != selection.generation or current_operation(db, task_id)):
                raise RequestError(409, "TASK_CHANGED", "翻译任务已更新，请查看后台任务。")
            if workflow and len(preview["stages"])==2:
                whole.enqueue(db,task_id,preview["stages"][0],selection.quote,False)
            if action == "generate" and not task["started"]:
                action = "start"
                selection = Command(action="start", **task_bindings(task)) if task.get("preferred") else Command(action="start")
            elif action == "generate":
                raise RequestError(409, "TASK_CHANGED", "请进入译文详情继续已有任务。")
            else:
                action = "regenerate"
        if action == "switch":
            reject_if(not selection.version, 422, "VERSION_UNAVAILABLE", "请选择版本。")
            from .pdf_reading import historical
            historical(root, paper_id, selection.version)
            db.execute("UPDATE tex_tasks SET readable_version=? WHERE id=?", (selection.version, task_id))
            return
        if action == "discard":
            if not selection.quote or not fetch_one(db, "SELECT 1 FROM retranslation_items WHERE task_id=?",(task_id,)):
                raise RequestError(409, "TASK_CHANGED", "请确认放弃本轮重译。")
            db.execute("""DELETE FROM tex_partial_fragments WHERE task_id=? AND item_id IN
                          (SELECT item_id FROM retranslation_items WHERE task_id=?)""", (task_id, task_id))
            db.execute("""UPDATE tex_operations SET state='cancelled' WHERE task_id=? AND state='queued' AND
                       (id IN (SELECT operation_id FROM retranslation_items WHERE task_id=?) OR
                        id IN (SELECT compile_id FROM retranslation_items WHERE task_id=?))""", (task_id,task_id,task_id))
            op = scalar(db, "SELECT operation_id FROM retranslation_items WHERE task_id=?", (task_id,))
            log = translation_trace.local_change(db,task_id,op,"cancelled")
            db.execute("DELETE FROM retranslation_items WHERE task_id=?", (task_id,))
            db.execute("UPDATE tex_tasks SET state=?,error_code=NULL WHERE id=?", ("paused" if current_operation(db,task_id) else "attention",task_id))
            return log
        if action=="edit_stage": return edit_stage(db, task, translations, selection)
        if action not in {"resume", "budget", "rebind","repair_stage","skip_stage"} and fetch_one(db,
                "SELECT 1 FROM retranslation_items WHERE task_id=?", (task_id,)):
            raise RequestError(409, "TEX_BUSY", "请先继续并完成当前重译。")
        if action == "budget":
            set_budget(db, task_id, selection)
            return
        if action == "rebind":
            chosen = catalog.snapshot("translation", selection.binding) if hasattr(catalog, "snapshot") else selection.binding
            require_binding(catalog, chosen, settings)
            if selection.operation_id is not None:
                row = db.execute("""UPDATE tex_operations SET override_binding=? WHERE id=? AND task_id=?
                                  AND state IN ('queued','selected') AND override_binding IS NOT NULL""",
                                 (binding_json(chosen),selection.operation_id,task_id))
                reject_if(not row.rowcount, 409, "TASK_CHANGED", "原范围已改变，请刷新。")
                return
            column = "translation_binding" if selection.phase == "translation" else "review_binding"
            db.execute(f"UPDATE tex_tasks SET {column}=?,state=CASE WHEN state='needs_rebind' THEN 'paused' ELSE state END "
                       "WHERE id=?", (binding_json(chosen), task_id))
            if selection.phase=="translation":
                db.execute("""UPDATE tex_operations SET override_binding=? WHERE task_id=? AND kind='translation' 
                          AND state='queued' AND override_binding=?""",
                       (binding_json(chosen),task_id,task[column]))
            return
        if action in {"edit", "restore"}:
            selected = scope(items, selection.ids, required=True)
            reject_if(len(selected) != 1, 422, "TEX_SCOPE_REQUIRED", "请一次校订一个段落。")
            edit(db, task_id, selected[0], selection)
            for op in db.execute("SELECT id,remaining_json FROM tex_operations WHERE task_id=? AND kind='retry' AND state IN ('selected','queued')", (task_id,)):
                keep = [k for k in json.loads(op["remaining_json"]) if k != selected[0]["id"]]
                db.execute("UPDATE tex_operations SET remaining_json=? WHERE id=?", (dump(keep),op["id"]))
            return
        if action == "confirm":
            issue = fetch_one(db, "SELECT * FROM tex_issues WHERE task_id=? AND id=? AND active=1",
                               (task_id, selection.issue_id))
            reject_if(not issue or not confirmable(issue), 409, "TEX_ISSUE_UNAVAILABLE", "请补译缺失段落，或刷新疑点列表。")
            db.execute("UPDATE tex_issues SET confirmed=1 WHERE id=?", (issue["id"],))
            return
        if action in ("repair_stage","skip_stage","resume"):
            whole.cancel_pending(db,task_id)
            reject_if(action!="resume" and (not preview or not preview["ids"]), 409, "TASK_CHANGED", "请重新确认暂存范围。")
            db.execute("UPDATE tex_operations SET recovery_mode=? WHERE task_id=? AND state='queued' AND kind='retry'",
                       (None if action=="resume" else action, task_id))
            if not fetch_one(db, "SELECT 1 FROM tex_operations WHERE task_id=? AND state IN ('queued','selected','local')",
                              (task_id,)):
                return
            db.execute("UPDATE tex_tasks SET hold_queue=0 WHERE id=?", (task_id,))
        elif action == "regenerate":
            retranslate(db, task, translations, catalog, settings)
        elif action in {"sample", "fill"}:
            # Re-check both the quoted scope and the selected provider while holding the write lock.
            records = fragment_rows(db, task_id)
            missing = [item for item in translations if records[item["id"]]["revision"] == 0]
            binding = read_binding(task["translation_binding"])
            if (not task["started"] or not missing or not binding or binding != selection.binding
                    or current_operation(db, task_id) or generation(db, task_id) != selection.generation
                    or selection.ids != [item["id"] for item in (sample(db, task_id, missing, binding) if action=="sample" else missing)]):
                raise RequestError(409, "TASK_CHANGED", "待补译段落或模型已变化，请刷新后确认。")
            require_binding(catalog, binding, settings)
            # The translation worker skips any segment edited while the queue was paused.
            queue(db, task_id, "translation", [selection.ids], binding)
            if action == "fill":
                queue(db, task_id, "compile", [[]])
            else:
                db.execute("UPDATE tex_tasks SET state='queued',error_code=NULL,hold_queue=0 WHERE id=?", (task_id,))
                return
            db.execute("UPDATE tex_tasks SET hold_queue=0 WHERE id=?", (task_id,))
        elif action == "start":
            reject_if(task["started"], 409, "TEX_ALREADY_STARTED", "任务已生成，请继续或选择范围补译。")
            fragments = fragment_rows(db, task_id)
            missing = [item for item in translations if not fragments[item["id"]]["tex"]]
            if missing or selection.translation or selection.review:
                translation, review = default_bindings(catalog, selection)
                require_binding(catalog, translation, settings)
                require_binding(catalog, review, settings)
                db.execute("UPDATE tex_tasks SET translation_binding=?,review_binding=? WHERE id=?",
                           (binding_json(translation), binding_json(review), task_id))
            set_budget(db, task_id, selection)
            queue(db, task_id, "translation", [[i["id"] for i in missing]] if missing else [])
            queue(db, task_id, "compile", [[]], auto_review=False)
            db.execute("UPDATE tex_tasks SET started=1,hold_queue=0 WHERE id=?", (task_id,))
        elif action in {"retry", "review"}:
            if selection.quote and fetch_one(db, "SELECT 1 FROM tex_operations WHERE task_id=? AND state='selected'",(task_id,)):
                raise RequestError(409,"TEX_BUSY","请先继续已暂停的所选范围，避免重复提交。")
            _, override, _, groups = selection_groups(db, task, selection, catalog, items, translations, settings=settings)
            if not groups: return
            # Remove only explicitly superseded IDs from queued operations. Leave the rest held.
            removed = {item_id for group in groups for item_id in group}
            kinds = ("review", "review") if action == "review" else ("translation", "retry")
            for row in db.execute("""SELECT id,state,remaining_json FROM tex_operations
                                     WHERE task_id=? AND state IN ('queued','selected') AND kind IN (?,?)""",
                                  (task_id, *kinds)):
                remaining = [item_id for item_id in json.loads(row["remaining_json"]) if item_id not in removed]
                db.execute("UPDATE tex_operations SET remaining_json=?,state=? WHERE id=?",
                           (dump(remaining), row["state"] if remaining else "done", row["id"]))
            queue(db, task_id, action, groups, override, state="selected")
            if action == "retry":
                queue(db, task_id, "compile", [[]], state="selected")
            db.execute("UPDATE tex_tasks SET hold_queue=1 WHERE id=?", (task_id,))
        elif action in {"compile", "publish"}:
            if action=="publish":
                whole.require(not whole.pending_review(db,task),"请先完成当前译文的终审确认并生成终审版。")
            # Local actions must work with a paused queue or unavailable credentials.
            queue(db, task_id, action, [[]], state="local")
            db.execute("UPDATE tex_tasks SET hold_queue=1 WHERE id=?", (task_id,))
        if workflow:
            whole.enqueue(db,task_id,preview["stages"][-1],preview["quote"],preview["auto_style"])
        db.execute("UPDATE tex_tasks SET state='queued',error_code=NULL WHERE id=?", (task_id,))


def history(root, paper_id, item_id):
    with connect(root) as db:
        task = task_row(db, paper_id)
        return fetch_dicts(db, """SELECT revision,tex,origin,old_unit_id,old_revision_id,created_at FROM tex_revisions
               WHERE task_id=? AND item_id=? ORDER BY revision DESC""", (task["id"], item_id))


def staged_info(db, tid):
    rows = fetch_all(db, """SELECT s.*,i.revision FROM retranslation_items s JOIN tex_items i USING(task_id,item_id)
                         WHERE s.task_id=? ORDER BY i.ordinal""", (tid,))
    if not rows: return {}
    op = rows[0]["operation_id"]
    sent = {k for r in db.execute("SELECT scope_json FROM tex_usage WHERE operation_id=?", (op,)) for k in json.loads(r[0])}
    events = db.execute("SELECT payload FROM translation_events WHERE operation=? AND kind='segment' ORDER BY seq", (op,))
    errors = {e["id"]: e["hits"] for e in (json.loads(r[0]) for r in events)}
    result = {}
    for row in rows:
        key = row["item_id"]
        state = "saved" if row["tex"] else "failed" if key in sent else "unsent"
        result[key] = dict(state=state, tex=row["tex"], operation=op, conflict=row["revision"]!=row["base_revision"],
                           revision=row["edits"] + int(bool(row["tex"])),
                           reasons=(errors.get(key) or ["历史原因不完整，证据不足"]) if state=="failed" else [])
    return result


def edit_stage(db, task, items, body):
    tid = task["id"]
    selected = scope(items, body.ids, required=True)
    item = selected[0] if len(selected)==1 else None
    row = staged_info(db, tid).get(item["id"]) if item else None
    if (not row or row["conflict"] or body.operation_id!=row["operation"] or body.revision!=row["revision"]
            or task["state"] not in ("paused","needs_rebind")):
        raise RequestError(409, "REVISION_CONFLICT", "暂存内容已变化，请刷新。")
    try:
        clean = tex_writer.validate_fragment(item, body.tex or "")
        tex_planning.check_content(item,clean)
    except ValueError:
        raise RequestError(422,"TEX_FRAGMENT_INVALID","请核对正文、数字、引用、公式标记与 TeX。")
    db.execute("UPDATE retranslation_items SET tex=?,edits=edits+1 WHERE task_id=? AND item_id=?", (clean,tid,item["id"]))
    op = row["operation"]
    keys = json.loads(scalar(db, "SELECT remaining_json FROM tex_operations WHERE id=?", (op,)))
    db.execute("UPDATE tex_operations SET remaining_json=? WHERE id=?", (dump([k for k in keys if k!=item["id"]]),op))

    return translation_trace.local_change(db,tid,op,"manual",item["id"])


def unknown_count(db, task_id):
    return scalar(db, """SELECT count(*) FROM tex_usage WHERE task_id=? AND (error_code IN
        ('MODEL_UNKNOWN','MODEL_NETWORK','MODEL_TIMEOUT','TEX_INTERRUPTED') OR (source='unknown' AND error_code IS NOT NULL))""",
        (task_id,))


def recovery_info(db, task_id, staged=None):
    if staged is None:
        staged = staged_info(db, task_id)
    last = fetch_one(db, "SELECT scope_json,error_code FROM tex_usage WHERE task_id=? ORDER BY id DESC LIMIT 1", (task_id,))
    last_ids = json.loads(last[0]) if last and last[1] else []
    if staged:
        failed = [k for k, v in staged.items() if v["state"] == "failed"]
    else:
        failed = column(db, "SELECT item_id FROM tex_items WHERE task_id=? AND status='failed' ORDER BY ordinal", (task_id,))
        if last_ids:
            failed = list(dict.fromkeys(failed + column(db, "SELECT item_id FROM tex_issues WHERE task_id=? AND origin='request' AND active=1", (task_id,))))
    last_op = fetch_one(db, "SELECT kind,state,override_binding FROM tex_operations WHERE task_id=? ORDER BY id DESC LIMIT 1",(task_id,))
    sampled = bool(last_op and last_op["kind"]=="translation" and last_op["state"]=="done" and last_op["override_binding"])
    unsaved = sum(v["tex"] is None for v in staged.values())
    return dict(unsent_count=unsaved - len(failed) if unsaved else 0, staged=bool(staged), sampled=sampled,
                failed_count=len(failed), failed_id=next((k for k in last_ids if k in failed), failed[0] if failed else None),
                unknown_count=unknown_count(db, task_id))


def planned_batches(db, task_id, items, binding, translations=None, *, fresh=False):
    if translations is None and tex_planning.chapter_mode(binding):
        partial = set() if fresh else {r[0] for r in db.execute(
            "SELECT DISTINCT item_id FROM tex_partial_fragments WHERE task_id=?", (task_id,))}
        return list(tex_planning.chapter_batches(items, partial))
    failures = {}
    for row in db.execute("""SELECT scope_json FROM tex_usage WHERE task_id=? AND error_code IN
        ('MODEL_TIMEOUT','MODEL_LENGTH','MODEL_JSON','MODEL_ORDER')
        AND phase IN ('translation','review','retry') AND binding_json=?""", (task_id,binding_json(binding))):
        for key in json.loads(row[0]):
            failures[key] = failures.get(key, 0)+1
    target = tex_planning.batch_target(binding)
    partial = set() if fresh or translations is not None else {r[0] for r in db.execute(
        "SELECT DISTINCT item_id FROM tex_partial_fragments WHERE task_id=?", (task_id,))}
    result = []
    for group in tex_planning.batches(items,binding,translations):
        depth = max(failures.get(i["id"],0) for i in group)
        for batch in tex_planning.batches(group,binding,translations,depth):
            size = min(tex_planning.INPUT_TARGET,max(240,target >> min(depth,3)))
            # A previously split item must never be bundled with another paragraph.
            if any(i["id"] in partial for i in batch):
                result.extend(([i],size) for i in batch)
            else:
                result.append((batch,size))
    return result


def part_digest(text):
    return str(len(text))+":"+hashlib.sha256(text.encode()).hexdigest()


def paragraph_parts(db, task_id, item, target):
    """Reconstruct the exact committed prefix and replan only the uncommitted suffix."""
    source = tex_planning.text_for_prompt(item).strip()
    prefix = []
    for row in db.execute("""SELECT part,source_digest FROM tex_partial_fragments
                             WHERE task_id=? AND item_id=? ORDER BY part""",(task_id,item["id"])):
        size, sep, digest = row["source_digest"].partition(":")
        if not sep or not size.isdigit() or row["part"] != len(prefix)+1:
            break
        text = source[:int(size)]
        if not text or part_digest(text)!=row["source_digest"]:
            break
        prefix.append(item | {"prompt_source":text,"cached":True})
        source = source[len(text):].lstrip()
    if not prefix: return tex_planning.split_paragraph(item,target)
    if not source: return prefix
    rest = item | {"prompt_source":source,"markers":{k:v for k,v in item.get("markers",{}).items() if k in source}}
    return prefix+tex_planning.split_paragraph(rest,target)


def sample(db, task_id, missing, binding):
    return planned_batches(db,task_id,missing[:4],binding)[0][0] if missing else []


def quotation(db, root, task, body, catalog, session=None):
    from . import tex_final_review as whole
    task = dict(task)
    tid, action = task["id"], body.action
    plan = json.loads(task["plan_json"])["items"]
    records = fragment_rows(db, tid)
    subjects = [i for i in plan if i["translate"]]
    missing = [i for i in subjects if not records[i["id"]]["tex"]]
    bind = read_binding(task["translation_binding"])
    if action in ("start","generate") or (not bind and action=="regenerate"):
        bind,_ = default_bindings(catalog, body if action=="start" else Command(action="start"))
    jobs = []
    if action=="sample" and not bind:
        raise RequestError(409,"MODEL_REBIND_REQUIRED",ERRORS["MODEL_REBIND_REQUIRED"])
    staged = staged_info(db,tid)
    if action=="resume" and any(v["conflict"] for v in staged.values()):
        raise RequestError(409,"REVISION_CONFLICT","基准修订已变化，请检查暂存内容。")
    if action in ("repair_stage","skip_stage"):
        if not staged or task["state"]!="paused" or any(v["conflict"] for v in staged.values()):
            raise RequestError(409,"TASK_CHANGED","本轮重译已改变。")
        op = fetch_one(db, "SELECT * FROM tex_operations WHERE id=? AND state='queued'",(next(iter(staged.values()))["operation"],))
        reject_if(not op, 409, "TASK_CHANGED", "重译范围已变化。")
        wanted = "failed" if action=="repair_stage" else "unsent"
        scope_ids = set(json.loads(op["remaining_json"]))
        jobs.append(([i for i in subjects if i["id"] in scope_ids and staged.get(i["id"],{}).get("state")==wanted],
                     read_binding(op["override_binding"]) or bind,False))
    elif action=="resume":
        for op in db.execute("SELECT * FROM tex_operations WHERE task_id=? AND state IN ('queued','selected','local') ORDER BY id",(tid,)):
            if op["kind"] not in MODEL_PHASES: continue
            review = op["kind"]=="review"
            model = (None if task.get("preferred") else read_binding(op["override_binding"])) or (read_binding(task["review_binding"]) if review else bind)
            ids = set(json.loads(op["remaining_json"]))
            jobs.append(([i for i in (missing if op["kind"]=="translation" else plan) if i["id"] in ids],model,review))
    elif action=="regenerate":
        jobs.append((retranslation_targets(db, tid, subjects), bind, False))
    elif action in ("retry", "review"):
        selected, _, model, groups = selection_groups(db, task, body, catalog, plan, subjects, records=records)
        for ids in groups:
            jobs.append(([i for i in selected if i["id"] in ids], model, action == "review"))
    elif action in ("sample","fill","generate","start"):
        jobs.append((sample(db,tid,missing,bind) if action=="sample" else missing,bind,False))
    ids, count, models, reasoning = [], 0, [], []
    for items, model, review in jobs:
        if not model and items:
            raise RequestError(409,"MODEL_REBIND_REQUIRED",ERRORS["MODEL_REBIND_REQUIRED"])
        if not items: continue
        material = review_material(items,records,{i["id"] for i in items},plan) if review else None
        models.append(model.model_dump())
        if hasattr(catalog, "reasoning"):
            try:
                reasoning.append(catalog.reasoning(model, "ReviewOutput" if review else "TranslationOutput"))
            except ModelError as exc:
                raise RequestError(409, exc.code, model_error_data(exc.code)["message"]) from None
        else:
            reasoning.append(None)
        for group,target in planned_batches(db,tid,items,model,material,fresh=action=="regenerate"):
            ids.extend(i["id"] for i in group)
            if len(group)==1 and action=="regenerate":
                count += len(tex_planning.split_paragraph(group[0],target))
            elif len(group)==1 and not review:
                count += sum(not part.get("cached") for part in paragraph_parts(db,tid,group[0],target))
            else:
                count += 1
    rates = {k:getattr(body,k) if k in body.model_fields_set else task[k] for k in ("input_rate","output_rate","cost_limit")}
    data = dict(ids=ids,batches=count,models=models,reasoning=reasoning,**rates,unknown=unknown_count(db,tid))
    if action=="final_review" or getattr(body,"workflow",None)=="full":
        whole.verify_source(root,task)
        data["stages"] = whole.quote(db,task,catalog,body)
        data["auto_style"] = body.auto_style
        if action=="final_review":
            data["ids"] = [i["id"] for i in subjects]
            data["batches"] = data["stages"][0]["calls"]
    context = whole.context(db, task)
    if jobs and count:
        notes = context[3]
        extra = whole.size(notes) if notes else (4096 if getattr(body,"workflow",None)=="full" else 0)
        data["input_estimate"] = sum(len(tex_planning.text_for_prompt(i).encode()) for i in plan if i["id"] in ids)+count*(2048+extra)
        data["output_estimate"] = sum(tex_planning.segment_cost(i,{})*3 for i in plan if i["id"] in ids)+2816*count
    snapshot = [str(root.resolve()),task["paper_id"],task["source_sha256"],generation(db,tid),task["state"],
                task["translation_binding"],task["review_binding"],task["cost_limit"],action,data,
                body.model_dump(exclude={"quote","ids","generation","binding"},exclude_unset=True),
                [r["revision"] for r in records.values()],scalar(db, "SELECT max(id) FROM tex_usage WHERE task_id=?",(tid,))]
    snapshot.append(whole.digest(context[1:]))
    snapshot.append([(k,v["revision"],v["state"]) for k,v in staged.items()])
    if session:
        snapshot.append(session)
    return data | {"quote":hashlib.sha256(dump(snapshot).encode()).hexdigest()}


def quote(root,paper_id,body,catalog, session=None):
    with connect(root, transaction="deferred") as db:
        task = task_row(db,paper_id)
        if body.action in PAID_ACTIONS:
            task = next_submission(task, catalog, body.action)
        return quotation(db,root,task,body,catalog,session)
