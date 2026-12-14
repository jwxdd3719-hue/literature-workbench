"""Process one scoped request at a time, committing each validated paragraph independently."""

import asyncio
import json
import logging
from collections import Counter
from uuid import uuid4

from pydantic import ValidationError

from . import translation_trace as trace, translation_private
from .model_client import request_timeouts
from . import pdf_reading, ref_tex, tex_final_review as whole
from . import library, tex_planning as planning, tex_tasks as tasks
from .worker_lifecycle import cancel_and_drain, claim_local, local_operation
from .db import connect, dump, fetch_all, fetch_one, scalar, execute_once
from .errors import RequestError, invalid_if
from .model_client import ModelClient, ModelError, GPT6, model_capability
from .pdf import tex_writer


LOG = logging.getLogger("workbench")
REVIEW_CODES = {"omission", "formula", "number", "conclusion", "citation", "terminology", "layout"}


class Held(Exception):
    def __init__(self, state, code=None):
        self.state, self.code = state, code


class TexWorker:
    def __init__(self, settings, catalog, transport=None):
        self.settings, self.root, self.catalog = settings, settings.data_dir, catalog
        self.model = ModelClient(settings, transport)
        self.loop_task = None
        self.preflight_ok = False
        self.wake = asyncio.Event()

    def start(self):
        with connect(self.root, transaction="immediate") as db:
            db.execute("DELETE FROM tex_usage WHERE operation_id IN (SELECT op FROM whole_runs WHERE sent=0 AND state='reserved')")
            db.execute("""UPDATE tex_usage SET error_code='MODEL_UNKNOWN' WHERE source='unknown'
                          AND error_code IS NULL AND operation_id IN (SELECT id FROM tex_operations WHERE state='running')""")
            db.execute("""UPDATE tex_operations SET state=dispatch_state,dispatch_state=NULL WHERE state='running'""")
            db.execute("""UPDATE tex_tasks SET state='paused',error_code='TEX_INTERRUPTED'
                          WHERE state IN ('running','pausing','queued')""")
            db.execute("""UPDATE tex_operations SET state='cancelled' WHERE task_id IN
                          (SELECT task FROM whole_runs w JOIN tex_operations o ON o.id=w.op
                           WHERE o.kind='understanding' AND o.state='queued' AND w.state!='done') AND state='queued'""")
            db.execute("""DELETE FROM retranslation_items WHERE tex IS NULL AND edits=0 AND operation_id IN
                          (SELECT id FROM tex_operations WHERE state='cancelled')""")
            whole.cancel_pending(db)
            db.execute("UPDATE whole_runs SET state='interrupted' WHERE state IN ('checking','waiting','reserved')")
            db.execute("UPDATE whole_runs SET state='pending' WHERE state='compiling' AND compiler NOT IN (SELECT id FROM tex_operations WHERE state='local')")
            pending = trace.recover(db)
            db.execute("UPDATE tex_tasks SET retain_once=0 WHERE retain_once<>0")
        try:
            translation_private.files(self.settings)
        except OSError:
            LOG.warning("event=evidence_cleanup_pending")
        for run in pending:
            try:
                trace.project(self.settings, run)
            except OSError:
                LOG.warning("event=trace_pending")
        self.loop_task = asyncio.create_task(self.loop())

    async def close(self):
        await cancel_and_drain(self.loop_task)
        await self.model.close()

    def claim(self):
        with connect(self.root, transaction="immediate") as db:
            operation = fetch_one(db, """SELECT o.* FROM tex_operations o JOIN tex_tasks t ON t.id=o.task_id
                                      WHERE t.state='queued' AND (o.state IN ('local','selected')
                                          OR (o.state='queued' AND t.hold_queue=0))
                                      ORDER BY (o.state='local') DESC,o.id LIMIT 1""")
            if not operation: return None
            task_id = operation["task_id"]
            db.execute("UPDATE tex_operations SET state='running',dispatch_state=? WHERE id=?",
                       (operation["state"], operation["id"]))
            task = fetch_one(db, "UPDATE tex_tasks SET state='running' WHERE id=? RETURNING *", (task_id,))
            if operation["kind"]!="understanding":
                db.execute("UPDATE tex_tasks SET retain_once=0 WHERE id=?", (task_id,))
            return task, operation

    async def loop(self):
        while True:
            self.wake.clear()
            claimed = await claim_local(self.claim)
            if not claimed:
                await self.wake.wait()
                continue
            task, operation = claimed
            state, error, held = None, None, False
            try:
                self.trace = None
                self.trace = trace.Trace(self.settings, task, operation)
                self.flush()
                state, error = await self.run(task, operation)
            except Held as stop:
                state, error, held = stop.state, stop.code, True
            except asyncio.CancelledError:
                self.finish(task, operation, "paused", "TEX_INTERRUPTED", held=True)
                raise
            except RequestError as failure:
                error = failure.error["code"]
            except Exception:
                LOG.error("event=tex_operation_failed task=%s kind=%s", task["id"], operation["kind"])
                error = "TEX_PROCESS_FAILED"
            self.finish(task, operation, state, error, held)

    def flush(self):
        try:
            self.trace.flush()
        except OSError:
            raise Held("paused", "TEX_TRACE_FAILED") from None

    def finish(self, task, operation, state, error, held=False):
        if held and operation["kind"] in whole.AGENTS and not error:
            error = "TEX_INTERRUPTED"
        with connect(self.root, transaction="immediate") as db:
            db.execute("UPDATE tex_operations SET state=?,dispatch_state=NULL WHERE id=?",
                       (operation["state"] if held else "failed" if error else "done", operation["id"]))
            if operation["kind"] in whole.AGENTS and error:
                db.execute("""DELETE FROM tex_usage WHERE operation_id=? AND EXISTS
                              (SELECT 1 FROM whole_runs WHERE op=? AND sent=0)""",(operation["id"],operation["id"]))
            if error=="FINAL_PENDING":
                db.execute("UPDATE tex_operations SET state='done' WHERE id=?",(operation["id"],))
            if error or held:
                whole.cancel_pending(db,task["id"])
                if db.execute("UPDATE whole_runs SET state='pending',failure=? WHERE compiler=? AND state='compiling'",(error,operation["id"])).rowcount:
                    db.execute("UPDATE tex_operations SET state='failed' WHERE id=?",(operation["id"],))
                    state,held = "attention",True
            if operation["kind"] in whole.AGENTS and error and error!="FINAL_PENDING":
                db.execute("UPDATE whole_runs SET state='failed',failure=? WHERE op=?",(error,operation["id"]))
                db.execute("UPDATE tex_operations SET state='failed' WHERE id=?",(operation["id"],))
                if operation["kind"]=="understanding":
                    db.execute("UPDATE tex_operations SET state='cancelled' WHERE task_id=? AND state='queued'",(task["id"],))
                    db.execute("DELETE FROM retranslation_items WHERE task_id=? AND operation_id IN (SELECT id FROM tex_operations WHERE state='cancelled')",(task["id"],))
                held,state=True,"attention"
            staged = fetch_one(db, "SELECT 1 FROM retranslation_items WHERE task_id=?", (task["id"],))
            if error and not held:
                pausing = scalar(db, "SELECT state FROM tex_tasks WHERE id=?", (task["id"],))=="pausing"
                if staged or pausing or operation["kind"] in {"retry", "review"}:
                    db.execute("UPDATE tex_operations SET state=? WHERE id=?", (operation["state"], operation["id"]))
                    held, state = True, "paused"
                elif operation["kind"] == "translation":
                    db.execute("UPDATE tex_operations SET state='cancelled' WHERE task_id=? AND state='queued'",
                               (task["id"],))
                    state = "attention"
            current = fetch_one(db, "SELECT state,hold_queue,error_code FROM tex_tasks WHERE id=?", (task["id"],))
            waiting = {row[0] for row in db.execute("""SELECT DISTINCT state FROM tex_operations WHERE task_id=?
                                                       AND state IN ('queued','local','selected')""", (task["id"],))}
            opens = fetch_one(db, "SELECT 1 FROM tex_issues WHERE task_id=? AND active=1 AND confirmed=0",
                               (task["id"],))
            if (current["state"] == "pausing" or operation["state"] == "local") and waiting:
                state = "paused"
            elif not held and (waiting & {"local", "selected"} or ("queued" in waiting and not current["hold_queue"])):
                state = "queued"
            elif not held and waiting:
                state = "paused"
            elif not state:
                incomplete = fetch_one(db, "SELECT 1 FROM tex_items WHERE task_id=? AND status IN ('failed','missing')",(task["id"],))
                state = "attention" if opens or error or incomplete else "compiled"
            if self.trace:
                self.trace.add(db, "finish", state=state, error=error, **trace.progress(db, operation["id"]))
            db.execute("UPDATE tex_tasks SET state=?,error_code=? WHERE id=?",
                       (state, error or (current["error_code"] if state == "queued" else None), task["id"]))

        if self.trace:
            try:
                self.flush()
            except Held:
                with connect(self.root) as db:
                    whole.cancel_pending(db,task["id"])
                    db.execute("UPDATE tex_tasks SET state='paused',error_code='TEX_TRACE_FAILED' WHERE id=?", (task["id"],))

    async def run(self, task, operation):
        plan = json.loads(task["plan_json"])
        kind = operation["kind"]
        paper, source = library.pdf_location(self.root, task["paper_id"])
        if paper["sha256"] != task["source_sha256"] or paper["version_state"] != "ready":
            raise RequestError(409, "VERSION_UNAVAILABLE", "原 PDF 版本已改变。")
        if kind in whole.AGENTS: return await whole.execute(self,task,operation)
        if kind in {"compile", "publish"}:
            return await self.compile(task, operation, plan, source)
        return await self.request(task, operation, plan)

    async def preflight(self, task_id):
        if self.preflight_ok: return
        folder = self.root / "tex-artifacts" / str(task_id)
        try:
            await local_operation(tex_writer.preflight)
        except (OSError, tex_writer.TexCompileError) as error:
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "preflight.log").write_text(str(error), encoding="utf-8")
            raise Held("paused", "TEX_PREFLIGHT_FAILED") from None
        self.preflight_ok = True

    def connection(self, binding):
        try:
            return tasks.resolve(self.catalog, binding, self.settings)
        except ModelError:
            raise Held("needs_rebind", "MODEL_REBIND_REQUIRED") from None

    async def request(self, task, operation, plan):
        kind, task_id = operation["kind"], task["id"]
        is_review = kind == "review"
        ids = set(json.loads(operation["remaining_json"]))
        with connect(self.root) as db:
            saved = tasks.fragment_rows(db, task_id)
            items = [item for item in plan["items"] if item["id"] in ids]
            mode = operation["recovery_mode"]
            if mode:
                staged = tasks.staged_info(db,task_id)
                wanted = "failed" if mode=="repair_stage" else "unsent"
                items = [i for i in items if staged.get(i["id"],{}).get("state")==wanted]
            translations = None
            if is_review:
                translations = tasks.review_material(items, saved, ids, plan["items"])
                items = [item for item in items if item["id"] in translations]
            elif kind == "retry":
                tasks.ensure_unlocked(items,saved)
            elif kind == "translation":
                items = [item for item in items if not saved[item["id"]]["tex"]]
            if not items: return None, None
        binding = tasks.read_binding(operation["override_binding"] or
                                     task["review_binding" if is_review else "translation_binding"])
        self.connection(binding)
        await self.preflight(task_id)

        with connect(self.root) as db:
            batches = tasks.planned_batches(db, task_id, items, binding, translations)
        for batch, target in batches:
            self.trace.batch += 1
            code = await self.request_batch(task, operation, plan, batch, binding, translations, ids, target)
            if code:
                if mode=="skip_stage" and code in {"MODEL_CONTENT","MODEL_MARKER","MODEL_MISSING"} and self.local_failure:
                    continue
                return None, code
        if mode: raise Held("paused")
        return None, None

    async def request_batch(self, task, operation, plan, items, binding, translations, remaining, target):
        self.local_failure = False
        is_review = operation["kind"] == "review"
        connection = self.connection(binding)
        parts = []
        if not is_review and len(items)==1:
            with connect(self.root) as db:
                parts = tasks.paragraph_parts(db,task["id"],items[0],target)
        receipt = None
        try:
            if len(parts) > 1:
                text = await self.long_paragraph(task, operation, plan, items[0], parts, binding)
                answer = {"segments": [{"id": items[0]["id"], "tex": text}]}
            else:
                answer, receipt = await self.complete_request(
                    task, operation, plan, items, binding, connection, translations,
                )
        except ModelError as error:
            with connect(self.root) as db:
                self.failed_items(db, task["id"], items, error.code, is_review, operation["id"])
                for n, item in enumerate(items, 1):
                    self.trace.segment(db, item, n, None, [error.code])
            return error.code
        code = self.save_answers(task, operation, items, answer, binding, remaining)
        if code and receipt is not None:
            self.request_error(receipt, code)
        self.flush()
        return code

    async def long_paragraph(self, task, operation, plan, item, parts, binding):
        fragments = []
        for index, part in enumerate(parts, 1):
            digest = tasks.part_digest(planning.text_for_prompt(part))
            saved = execute_once(self.root, """SELECT tex FROM tex_partial_fragments
                                      WHERE task_id=? AND item_id=? AND part=? AND source_digest IN (?,?)""",
                                   (task["id"], item["id"], index, digest, digest.split(":")[1]))
            if saved:
                fragments.append(saved["tex"])
                continue
            connection = self.connection(binding)
            answer, receipt = await self.complete_request(task, operation, plan, [part], binding, connection,
                                                          position=(index, len(parts)))
            if answer.get("_failure"):
                self.request_error(receipt, answer["_failure"])
                raise ModelError(answer["_failure"])
            try:
                entries = planning.TranslationOutput.model_validate(answer).segments
                invalid_if(len(entries) != 1 or entries[0].id != item["id"])
                fragment = tex_writer.validate_fragment(part, entries[0].tex)
                planning.check_content(part,fragment)
            except (ValidationError, ValueError) as exc:
                code = answer.get("_failure") or ("MODEL_MARKER" if "标记" in str(exc) else
                    "MODEL_CONTENT" if str(exc)=="content" else "MODEL_OUTPUT_INVALID")
                self.request_error(receipt, code)
                raise ModelError(code) from None
            with connect(self.root) as db:
                self.trace.add(db, "part_saved", id=item["id"], page=item["page"], part=index,
                               checks=planning.content_metrics(part,fragment))
                db.execute("""INSERT INTO tex_partial_fragments(task_id,item_id,part,source_digest,tex) VALUES(?,?,?,?,?)
                              ON CONFLICT(task_id,item_id,part) DO UPDATE SET
                              source_digest=excluded.source_digest,tex=excluded.tex""",
                           (task["id"], item["id"], index, digest, fragment))
            self.flush()
            fragments.append(fragment)
        return " ".join(fragments)

    async def complete_request(self, task, operation, plan, items, binding, connection, translations=None, position=None):
        with connect(self.root, transaction="deferred") as db:
            knowledge = whole.digest(whole.context(db,task)[1:])
            request = planning.prompt(db, task["paper_id"], plan, items, translations)
            if operation["recovery_mode"]=="repair_stage":
                stage = tasks.staged_info(db,task["id"])
                for segment in request["segments"]:
                    segment["previous_checks"] = stage[segment["id"]]["reasons"]
        if position:
            request["paragraph_part"] = {"index": position[0], "count": position[1]}
        instructions, result_type = (planning.REVIEW, planning.ReviewOutput) if translations is not None else (
            planning.TRANSLATE, planning.TranslationOutput,
        )
        cost = sum(planning.segment_cost(item, translations or {}) for item in items)
        context, ceiling, _ = planning.limits(binding.model)
        capability = model_capability(connection.model_base_url, connection.model_name)
        if binding.reasoning_effort is not None:
            context = capability["context_tokens"] or context
            ceiling = capability["max_output_tokens"] or ceiling
            limit = max(2048, 768 + 3 * cost) if binding.reasoning_effort == "none" else planning.MAX_OUTPUT
        else:
            legacy_reserve = 2048 if binding.model in GPT6 and binding.model.endswith(("astra","sol")) else 0
            limit = max(2048, 768 + 3 * cost + legacy_reserve)
        # UTF-8 bytes leave headroom over the local token estimate, including request framing and schema.
        input_reserve = len((instructions + dump(request) + dump(result_type.model_json_schema())).encode("utf-8")) + 256
        output_cap = planning.MAX_OUTPUT
        if translations is None and planning.chapter_mode(binding):
            output_cap = planning.CHAPTER_OUTPUT
            limit = max(limit, 2816 + 3 * cost)
        output_limit = min(output_cap, ceiling, context - input_reserve, limit)
        if output_limit < 1024: raise ModelError("MODEL_LENGTH")
        new_ids = [item["id"] for item in items]
        timeout, total = request_timeouts(connection, True)
        with connect(self.root) as db:
            receipt = self.reserve(db, task, operation, new_ids, binding, input_reserve, output_limit,
                                   part=position[0] if position else None)
            self.trace.request = receipt
            self.trace.attempt = scalar(db, "SELECT count(*) FROM tex_usage WHERE operation_id=? AND scope_json=? AND part IS ?",
                (operation["id"], dump(new_ids), position[0] if position else None))
            self.trace.add(db, "intent", ids=new_ids, count=len(items), part=position, chapter=items[0].get("chapter"),
                           model=trace.safe(binding.model), effort=binding.reasoning_effort, input_budget=input_reserve,
                           input_rate=task["input_rate"], output_rate=task["output_rate"], output_budget=output_limit, connect_s=timeout.connect, read_s=timeout.read, total_s=total)
        try:
            self.flush()
        except Held:
            with connect(self.root) as db:
                db.execute("DELETE FROM tex_usage WHERE id=?", (receipt,))
                self.trace.add(db, "not_sent", error="TEX_TRACE_FAILED")
            raise
        try:
            with connect(self.root, transaction="immediate") as db:
                current = tasks.task_row(db,task["paper_id"])
                if (current["state"]!="running" or current["plan_json"]!=task["plan_json"]
                        or knowledge!=whole.digest(whole.context(db,current)[1:])):
                    db.execute("DELETE FROM tex_usage WHERE id=?",(receipt,))
                    self.trace.add(db,"not_sent",error="TEX_INTERRUPTED")
                    stopped = True
                else:
                    stopped = False
            if stopped: raise Held("paused","TEX_INTERRUPTED")
            answer = await self.model.complete(
                instructions, request, result_type, settings=connection, partial_field="segments",
                max_output_tokens=output_limit, record_usage=lambda usage: self.record_usage(receipt, usage),
            )
        except ModelError as error:
            self.request_error(receipt, error.code)
            raise
        except asyncio.CancelledError:
            self.request_error(receipt, "MODEL_UNKNOWN")
            raise
        return answer, receipt

    def reserve(self, db, task, operation, ids, binding, reserved_input, reserved_output, part=None):
        db.execute("BEGIN IMMEDIATE")
        current = fetch_one(db, "SELECT * FROM tex_tasks WHERE id=?", (task["id"],))
        if current["state"] != "running": raise Held("paused")
        phase = operation["kind"]
        if phase == "translation" and operation["override_binding"]:
            # A missing-only repair uses the translation worker's skip-saved check.
            phase = "retry"
        if phase == "translation":
            current_ids = set(ids)
            previous_scopes = db.execute("SELECT scope_json FROM tex_usage WHERE operation_id=? AND part IS ?",
                                         (operation["id"], part))
            if any(not current_ids.isdisjoint(json.loads(previous[0])) for previous in previous_scopes):
                phase = "retry"
        if current["cost_limit"] is not None:
            total = 0.0
            for previous in db.execute("""SELECT input_tokens,output_tokens,reserved_input,reserved_output,
                                                 price_input,price_output,source FROM tex_usage WHERE task_id=?""",
                                       (task["id"],)):
                for direction in ("input", "output"):
                    tokens = previous[direction + "_tokens"]
                    if tokens is None or previous["source"] != "api":
                        tokens = previous["reserved_" + direction]
                    rate = previous["price_" + direction]
                    total += tokens * (rate if rate is not None else current[direction + "_rate"])
            request_budget = reserved_input * current["input_rate"] + reserved_output * current["output_rate"]
            if (total + request_budget) / 1_000_000 > current["cost_limit"]:
                raise Held("paused", "TEX_COST_LIMIT")
        return db.execute(
            """INSERT INTO tex_usage(task_id,operation_id,phase,binding_json,scope_json,reserved_input,reserved_output,
                                     price_input,price_output,part) VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (task["id"], operation["id"], phase, tasks.binding_json(binding), dump(ids), reserved_input,
             reserved_output, current["input_rate"], current["output_rate"], part)).lastrowid
    def record_usage(self, receipt, usage):
        with connect(self.root) as db:
            db.execute("""UPDATE tex_usage SET input_tokens=?,output_tokens=?,total_tokens=?,source=?,finish_reason=?,
                          reasoning_tokens=?,reasoning_parameters=?
                          WHERE id=?""", (usage.input_tokens, usage.output_tokens, usage.total_tokens, usage.source,
                                          usage.finish_reason, usage.reasoning_tokens,
                                          dump(usage.reasoning_parameters), receipt))

            self.trace.add(db, "receipt", http=usage.http_status, provider=trace.safe(usage.provider_id),
                           ms=usage.elapsed_ms, timeout=usage.timeout_phase, input=usage.input_tokens,
                           output=usage.output_tokens, total=usage.total_tokens, reasoning=usage.reasoning_tokens,
                           source=usage.source, finish=trace.safe(usage.finish_reason),
                           result="结果未知" if usage.http_status is None else "收到响应")

    def request_error(self, receipt, code):
        execute_once(self.root, "UPDATE tex_usage SET error_code=? WHERE id=?", (code, receipt))

    def failed_items(self, db, task_id, items, error, is_review, operation_id):
        if fetch_one(db, "SELECT 1 FROM retranslation_items WHERE operation_id=?", (operation_id,)):
            return
        for item in items:
            origin = "review_request" if is_review else "request"
            message = (tasks.ERRORS.get(error) or (tasks.model_error_data(error) or {}).get("message", error))
            tasks.save_issue(db, task_id, origin, item["id"], error, item["page"], message)
            if not is_review:
                db.execute("""UPDATE tex_items SET status='failed' WHERE task_id=? AND item_id=? AND revision=0""",
                           (task_id, item["id"]))

    def save_answers(self, task, operation, items, answer, binding, remaining):
        task_id, is_review = task["id"], operation["kind"] == "review"
        schema = planning.ReviewedSegment if is_review else planning.TranslatedSegment
        raw_segments = answer.get("segments")
        segments = raw_segments if isinstance(raw_segments, list) else []
        entries = [e for e in segments if isinstance(e, dict) and isinstance(e.get("id"), str)]
        counts = Counter(e["id"] for e in entries)
        valid = {e["id"]: e for e in entries if counts[e["id"]] == 1}
        ids = {item["id"] for item in items}
        complete = len(entries) == len(segments)
        code = answer.get("_failure")
        if not complete or segments is not raw_segments:
            code = code or "MODEL_OUTPUT_INVALID"
        disorder = [k for k in counts if k in ids] != [i["id"] for i in items if i["id"] in counts]
        if disorder:
            code = code or "MODEL_ORDER"
            valid = {}
        with connect(self.root) as db:
            self.trace.add(db, "parsed", extra=sum(v for k,v in counts.items() if k not in ids),
                           duplicate=[k for k in counts if k in ids and counts[k]>1],
                           missing=sorted(ids-set(counts)), disorder=disorder, error=code)
        if set(counts) - ids:
            with connect(self.root) as db:
                if fetch_one(db, "SELECT 1 FROM retranslation_items WHERE operation_id=?", (operation["id"],)):
                    for n, item in enumerate(items, 1):
                        self.trace.segment(db, item, n, counts[item["id"]], ["EXTRA_ID"])
                    return "MODEL_OUTPUT_INVALID"
                tasks.save_issue(db, task_id, "protocol", items[0]["id"], "TEX_UNKNOWN_SEGMENT", items[0]["page"],
                                 "模型返回了本次范围外的段落 ID，已忽略。")
            complete = False
        for index, item in enumerate(items, 1):
            item_id = item["id"]
            metrics = {"content": "未检查", "tex": "未检查"}
            text = None
            raw = valid.get(item_id, {}).get("tex")
            if isinstance(raw, str):
                markers = Counter(tex_writer.MARKER.findall(raw))
                expected = Counter(item.get("markers", {}).keys())
                metrics.update(missing=sum((expected-markers).values()), extra=sum((markers-expected).values()),
                               chinese=len(tex_writer.HAN.findall(raw)), min_chinese=1)

            try:
                entry = schema.model_validate(valid.get(item_id))
                invalid_if(is_review and any(finding.code not in REVIEW_CODES for finding in entry.issues))
                text = None if is_review else tex_writer.validate_fragment(item, entry.tex)
                if text:
                    metrics.update(tex="通过", content=planning.content_metrics(item, text))
                    invalid_if(metrics["content"]["hits"], "content")
            except (ValidationError, ValueError) as exc:
                reason = "MODEL_OUTPUT_INVALID"
                if not counts[item_id]:
                    reason = "MODEL_MISSING"
                elif "标记" in str(exc):
                    reason = "MODEL_MARKER"
                elif "中文" in str(exc) or str(exc) == "content":
                    reason = "MODEL_CONTENT"
                code = code or reason
                flags = {"MISSING": not counts[item_id], "DUPLICATE": counts[item_id] > 1,
                         "ORDER": disorder, "MARKER": "标记" in str(exc),
                         "NO_CHINESE": "中文" in str(exc) or metrics.get("chinese") == 0}
                hits = [name for name, failed in flags.items() if failed]
                if str(exc) == "content":
                    hits.extend(metrics["content"]["hits"])
                if isinstance(raw,str) and not disorder and not is_review and metrics["content"]=="未检查":
                    metrics["content"] = planning.content_metrics(item, raw)
                    hits.extend(k for k in metrics["content"]["hits"] if k not in hits)
                if not hits or (reason=="MODEL_OUTPUT_INVALID" and counts[item_id]==1 and not disorder):
                    hits.append("SCHEMA" if isinstance(exc, ValidationError) else "TEX")
                metrics["tex"] = "拒绝" if "TEX" in hits else metrics["tex"]
                if task["retain_once"] and self.settings.diagnostics_dir and isinstance(raw,str) and not is_review:
                    try:
                        translation_private.retain(self.settings,self.trace.run,item,raw,text)
                        metrics["private"]="本机加密"
                    except OSError:
                        metrics["private"]="留存失败"
                with connect(self.root) as db:
                    self.failed_items(db, task_id, [item], reason, is_review, operation["id"])
                    self.trace.segment(db, item, index, counts[item_id], hits, metrics)
                complete = False
                continue
            with connect(self.root) as db:
                staged = False
                if is_review:
                    db.execute("UPDATE tex_issues SET active=0 WHERE task_id=? AND item_id=? AND origin='review'",
                               (task_id, item_id))
                    for finding in entry.issues:
                        tasks.save_issue(db, task_id, "review", item_id, finding.code, item["page"], finding.message)
                else:
                    staged = db.execute("""UPDATE retranslation_items SET tex=?
                                           WHERE operation_id=? AND item_id=?""", (text, operation["id"], item_id)).rowcount
                    if not staged:
                        tasks.save_revision(db, task_id, item_id, text, "model", tasks.binding_json(binding))
                if not staged and not is_review:
                    db.execute("UPDATE tex_issues SET active=0 WHERE task_id=? AND item_id=? AND origin='local' AND code='MISSING_TRANSLATION'",
                               (task_id,item_id))
                if not staged:
                    db.execute("UPDATE tex_issues SET active=0 WHERE task_id=? AND item_id=? AND origin=?",
                               (task_id, item_id, "review_request" if is_review else "request"))
                self.trace.segment(db, item, index, counts[item_id], [], metrics, saved=True)
                remaining.discard(item_id)
                db.execute("UPDATE tex_operations SET remaining_json=? WHERE id=?", (dump(sorted(remaining)), operation["id"]))
        self.local_failure = bool(valid) and any(k not in remaining for k in ids) and not disorder and not answer.get("_failure") and not (set(counts)-ids) and max(counts.values())==1
        return code if complete else code or "MODEL_OUTPUT_INVALID"

    async def compile(self, task, operation, plan, source):
        task_id = task["id"]
        with connect(self.root, transaction="deferred") as db:
            before = whole.material(db,task,"final_review")[0]["snapshot"]
            ref_version = ref_tex.refresh(db,task["paper_id"],plan)
            fragments = {key: row["tex"] for key, row in tasks.fragment_rows(db, task_id).items() if row["tex"]}
            staged = fetch_all(db, """SELECT s.*,i.revision,o.state FROM retranslation_items s
                                   JOIN tex_items i ON i.task_id=s.task_id AND i.item_id=s.item_id
                                   JOIN tex_operations o ON o.id=s.operation_id
                                   WHERE s.compile_id=?""", (operation["id"],))
            if staged:
                if any(not row["tex"] or row["revision"] != row["base_revision"] or row["state"] != "done"
                       for row in staged):
                    return "attention", "RETRANSLATION_FAILED"
                fragments.update({row["item_id"]: row["tex"] for row in staged})
            final_run,updates = whole.candidate(db,task,operation["id"])
            fragments.update(updates)
            changed = {r["item_id"] for r in staged} | set(updates)
            confirmed = {(row["item_id"], row["code"]) for row in tasks.issue_rows(db, task_id)
                         if row["confirmed"] and row["item_id"] not in changed}
            plan["glossary"] = [tuple(r) for r in db.execute(
                "SELECT term_en,term_zh FROM paper_terms WHERE paper_id=?",(task["paper_id"],))]
        version = uuid4().hex
        folder = self.root / "tex-artifacts" / str(task_id) / version
        previous = None
        old_version = task["readable_version"] or task["draft_version"]
        if old_version:
            previous = await local_operation(pdf_reading.candidate, self.root, task, old_version)
        published = None
        if operation["kind"] == "publish" and task["published_version"]:
            published = await local_operation(pdf_reading.candidate, self.root, task, task["published_version"])
        result = await local_operation(tex_writer.render, folder, source, plan, fragments, confirmed)
        validated = result["pdf"] and await local_operation(pdf_reading.candidate, self.root, task, version)
        if not validated:
            result["pdf"] = None
        with connect(self.root, transaction="immediate") as db:
            live = tasks.task_row(db,task["paper_id"])
            whole.require(before==whole.material(db,live,"final_review")[0]["snapshot"])
            if staged:
                current_stage = fetch_all(db, "SELECT item_id,base_revision,tex,edits FROM retranslation_items WHERE compile_id=?",
                                           (operation["id"],))
                whole.require({tuple(r) for r in current_stage}==
                              {(r["item_id"],r["base_revision"],r["tex"],r["edits"]) for r in staged})
                whole.require(live["state"]=="running")
                whole.verify_source(self.root,live)
            if operation["kind"]=="publish":
                whole.require(not whole.pending_review(db,live))
            if final_run and not result["zip"]:
                return "attention","TEX_COMPILE_FAILED"
            blocked = any(issue["code"] in tasks.BLOCKING_ISSUES for issue in result["issues"])
            if validated and blocked:
                # Keep diagnostic files, but never expose an unapproved PDF via draft_version fallback.
                (folder / "translation.pdf").rename(folder / "draft.pdf")
            self.trace.add(db,"compile_check", pdf=bool(validated), blocking=blocked,
                           issues=[dict(id=i["item_id"], page=i["page"], code=i["code"]) for i in result["issues"]])
            if staged:
                if not validated:
                    if previous and not task["readable_version"]:
                        db.execute("UPDATE tex_tasks SET readable_version=? WHERE id=?", (previous["version"], task_id))
                    if result["zip"]:
                        db.execute("UPDATE tex_tasks SET draft_version=? WHERE id=?", (version, task_id))
                    return "attention", "TEX_COMPILE_FAILED"
                if blocked:
                    if previous:
                        db.execute("UPDATE tex_tasks SET readable_version=? WHERE id=?",(previous["version"],task_id))
                    db.execute("UPDATE tex_tasks SET draft_version=? WHERE id=?",(version,task_id))
                    return "attention", "RETRANSLATION_QUALITY_FAILED"
                db.execute("""UPDATE tex_issues SET active=0 WHERE task_id=? AND origin='request'
                              AND item_id IN (SELECT item_id FROM retranslation_items WHERE compile_id=?)""",
                           (task_id, operation["id"]))
                for row in staged:
                    origin = fetch_one(db, """SELECT binding_json FROM tex_usage u,json_each(u.scope_json) s
                        WHERE operation_id=? AND s.value=? ORDER BY u.id DESC LIMIT 1""",
                        (row["operation_id"],row["item_id"]))
                    tasks.save_revision(db, task_id, row["item_id"], row["tex"],
                                        "manual" if row["edits"] else "model",
                                        None if row["edits"] else origin[0] if origin else task["translation_binding"])
                db.execute("DELETE FROM retranslation_items WHERE compile_id=?", (operation["id"],))
            if final_run and validated and not blocked:
                whole.verify_source(self.root,task)
                current = tasks.task_row(db,task["paper_id"])
                whole.verify_contract(self.catalog,current,final_run)
                whole.require(whole.candidate(db,current,operation["id"])[1]==updates and current["state"]=="running")
                for item,text in updates.items():
                    row = fetch_one(db, "SELECT decision FROM whole_decisions WHERE op=? AND item=?",(final_run["op"],item))
                    tasks.save_revision(db,task_id,item,text,"manual" if row[0]=="manual" else "final_review",
                                        dump(json.loads(final_run["contract"])["stage"]["binding"]))
                db.execute("UPDATE whole_runs SET state='done',final=?,failure=NULL WHERE op=?",(version,final_run["op"]))
            if validated and not blocked:
                for entry in (previous, published, validated):
                    if entry:
                        db.execute("INSERT OR IGNORE INTO translated_pdfs VALUES(?,?,?)",
                                   (task_id, entry["version"], entry["time"]))
            db.execute("UPDATE tex_issues SET active=0 WHERE task_id=? AND origin='local'", (task_id,))
            for issue in result["issues"]:
                tasks.save_issue(db, task_id, "local", issue["item_id"], issue["code"], issue["page"], issue["message"])
            if result["pdf"] and not blocked:
                # Keep the active reading PDF until the reviewed retranslation is compiled.
                follow = fetch_one(db, """SELECT op FROM whole_runs w JOIN tex_operations o ON w.op=o.id
                                    WHERE task=? AND kind='final_review' AND w.state='queued'""",(task_id,))
                snapshot = whole.material(db,live,"final_review")[0]["snapshot"]
                self.trace.add(db,"artifact",version=version,snapshot=snapshot)
                if follow:
                    db.execute("UPDATE whole_runs SET draft=?,snapshot=? WHERE op=?",(version,snapshot,follow["op"]))
                if not (follow and staged and previous):
                    db.execute("UPDATE tex_tasks SET readable_version=?,reference_version=? WHERE id=?",
                               (version,ref_version,task_id))
            elif previous:
                db.execute("UPDATE tex_tasks SET readable_version=? WHERE id=?", (previous["version"], task_id))
            if result["zip"]:
                db.execute("UPDATE tex_tasks SET draft_version=? WHERE id=?", (version, task_id))
            missing = any(item["translate"] and item["id"] not in fragments for item in plan["items"])
            doubts = any(not issue["confirmed"] for issue in tasks.issue_rows(db, task_id))
            if validated and blocked:
                return "attention", "TEX_ISSUES_PENDING"
            if operation["kind"] == "publish":
                if result["pdf"] and result["zip"] and not (missing or doubts):
                    db.execute("UPDATE tex_tasks SET published_version=? WHERE id=?", (version, task_id))
                    return "published", None
                return "attention", "TEX_ISSUES_PENDING" if result["pdf"] else "TEX_COMPILE_FAILED"
            if not result["pdf"]: return "attention", "TEX_COMPILE_FAILED"
            return ("attention" if missing or doubts else "compiled"), None
