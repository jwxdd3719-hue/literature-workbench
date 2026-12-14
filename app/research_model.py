"""Research-only model gateway. Requires a trusted bounded tariff and an enrolled shared ledger."""
import json
import time
import uuid
import sqlite3
import re
from dataclasses import asdict

from pydantic import ValidationError
from .db import column, connect, dump, fetch_one, scalar, execute_once, fetch_dicts
from .errors import RequestError
from .model_client import MODEL_ERRORS, ModelError, model_capability, reasoning_view
from .model_connections import ModelBinding
from .research import CONFLICT, require, nodes
from .research_review import digest,inputs,version,record,local
from .research_classification import Answers, PROTOCOL, PROMPT, decode, encode
from .research_mapping import location


class Gateway:
    def __init__(self,root,catalog,settings,client,ledger=None,rates=None):
        from .research_automatic import AutomaticAnalysis
        self.root,self.catalog,self.settings,self.client=root,catalog,settings,client
        self.ledger,self.rates=ledger,rates or {}
        self.auto=AutomaticAnalysis(self)

    def active(self,binding):
        require(binding is not None,"未配置主模型。")
        try:
            fixed=getattr(self.catalog,"resolve_primary",self.catalog.resolve)(binding,self.settings)
            reasoning_view(fixed, "Answers")
        except ModelError as exc:
            raise RequestError(409,"REBIND",MODEL_ERRORS.get(exc.code, exc.code) if exc.code!="MODEL_REBIND_REQUIRED" else
                               "主模型绑定或 API Key 不可用，请在模型设置中保存凭据并重新选择主模型。") from None
        rate=self.rates.get((binding.connection_id,binding.version,binding.model))
        require(rate,"主模型尚未配置费率，请在额度与核账中填写服务商费用上限。")
        require(self.ledger and self.ledger.identity and self.ledger.path.is_file(),"共享账本不可用，请检查额度与核账。")
        rate.check()
        maximum = model_capability(fixed.model_base_url, fixed.model_name)["max_output_tokens"]
        require(maximum is None or rate.output_tokens <= maximum, "请求输出上限超过模型限制，请核对费率设置。")
        try:
            self.ledger.assert_ready()
        except (OSError,sqlite3.Error):
            raise RequestError(409,"LEDGER_UNAVAILABLE","共享账本不可校验，仅可本地分析。") from None
        return fixed,rate

    def primary(self):
        if hasattr(self.catalog, "primary_binding"):
            return self.catalog.primary_binding()
        return self.catalog.role_choices()["primary"]

    def effort_revision(self):
        return self.catalog.effort_revision() if hasattr(self.catalog, "effort_revision") else 0

    def timed_instance(self):
        base = [str(self.root.resolve()), self.ledger.identity, PROTOCOL]
        revision = self.effort_revision()
        return digest([*base, revision] if revision else base)

    @staticmethod
    def library(db):
        return scalar(db, "SELECT uuid FROM research_identity")

    @staticmethod
    def budget(db,rate):
        row=fetch_one(db, "SELECT monthly,requests FROM research_budgets WHERE currency=?",(rate.currency,))
        return dict(row) if row else {"monthly":rate.monthly,"requests":rate.requests}

    def reserve(self,db,binding,rate,key):
        return self.ledger.reserve(binding.connection_id,rate,key,library=self.library(db),budget=self.budget(db,rate),
                                   instance=location(self.root))

    def billing_view(self):
        binding=self.catalog.role_choices()["primary"]
        rate=self.rates.get((binding.connection_id,binding.version,binding.model)) if binding else None
        with connect(self.root) as db:
            policies=fetch_dicts(db, "SELECT * FROM research_budgets ORDER BY currency")
            result={"binding":binding.model_dump() if binding else None,"tariff":asdict(rate) if rate else None,
                    "policies":policies,"ledger":None}
            if self.ledger:
                try:
                    ledger=self.ledger.snapshot(self.library(db),location(self.root))
                except (OSError,sqlite3.Error,RequestError):
                    result["message"]="共享账本不可校验，保留历史占用。"
                else:
                    for call in ledger["calls"]:
                        local=fetch_one(db, """SELECT c.state,c.usage,r.binding FROM research_calls c
                            JOIN research_runs r ON r.id=c.run WHERE c.id=?""",(call["id"],))
                        call["local_state"]=local["state"] if local else "unlinked"
                        call["usage"]=json.loads(local["usage"]) if local and local["usage"] else []
                        call["model"]=json.loads(local["binding"]).get("model") if local and local["binding"] else None
                    result["ledger"]=ledger
            return result

    def set_budget(self,currency,monthly,requests):
        require(isinstance(currency,str) and re.fullmatch("[A-Z]{3}",currency)
                and type(monthly) is int and 0<monthly<=10**15 and type(requests) is int and 0<requests<=10**7,
                "请输入三位币种代码、正整数微单位金额及请求次数。")
        execute_once(self.root, """INSERT INTO research_budgets VALUES(?,?,?) ON CONFLICT(currency)
                          DO UPDATE SET monthly=excluded.monthly,requests=excluded.requests""",(currency,monthly,requests))
        return self.billing_view()

    def reconcile(self,identifier,amount,proof):
        require(self.ledger,"共享账本不可用。")
        with connect(self.root, transaction="immediate") as db:
            row=fetch_one(db, "SELECT state FROM research_calls WHERE id=?",(identifier,))
            require(row and row["state"] in ("bounded","unknown","charged"),"等待调用完成或先核验账本关联。")
            try:
                self.ledger.reconcile(self.library(db),identifier,amount,proof,instance=location(self.root))
            except (OSError,sqlite3.Error):
                raise RequestError(409,"LEDGER_UNAVAILABLE","账本不可校验，原占用保留。") from None
        return self.billing_view()

    @staticmethod
    def available_paper(db,pid,automatic,recheck):
        require(not fetch_one(db, """SELECT 1 FROM research_items i JOIN research_runs r ON r.id=i.run
            WHERE i.paper=? AND i.state IN ('queued','sending')
            AND (? OR r.grant_token IS NOT NULL)""",(pid,automatic)),"已有自动或手动分析任务。")
        require(not fetch_one(db, """SELECT 1 FROM research_items WHERE paper=? AND state='unknown'""",(pid,)),
                "该论文有待核账请求")
        if not recheck:
            return not fetch_one(db, """SELECT 1 FROM research_suggestions s JOIN research_state p ON p.paper=s.paper
                JOIN research_items i ON i.fingerprint=s.fingerprint JOIN research_runs r ON r.id=i.run
                WHERE s.paper=? AND s.rev=p.rev AND s.epoch=p.epoch AND s.version=(SELECT max(id) FROM research_versions)
                AND s.status<>'stale' AND (? OR r.grant_token IS NOT NULL)""",(pid,automatic))
        return True

    def quoted_model(self, row, *, explain=False):
        binding = ModelBinding.model_validate_json(row["binding"])
        require(self.primary() == binding, "主模型连接或思考强度已变化，请重新预览。" if explain else CONFLICT)
        settings, rate = self.active(binding)
        require(asdict(rate) == json.loads(row["rate"]), "费率已变化，请重新预览。" if explain else CONFLICT)
        return binding, settings, rate

    @staticmethod
    def save_quote(db, session, purpose, model, rate, body, ceiling):
        token, expires = uuid.uuid4().hex, int(time.time()) + 600
        db.execute("""INSERT INTO research_quotes(id,session,expires,binding,rate,papers,ceiling,purpose)
            VALUES(?,?,?,?,?,?,?,?)""", (token, session, expires, dump(model), dump(asdict(rate)), dump(body), ceiling, purpose))
        return token, expires

    def preview(self,session,ids,ceiling,abstract=False,group=1,*,standards=False,propose=False,recheck=False,automatic=False):
        binding=self.primary()
        fixed,rate=self.active(binding)
        require(type(ceiling) is int and ceiling>0 and 1<=len(ids)<=500 and type(group) is int and 1<=group<=4)
        require(all(type(flag) is bool for flag in (abstract,standards,propose,recheck)))
        model=binding.model_dump()
        ready,blocked,reuse=[],[],[]
        with connect(self.root, transaction="immediate") as db:
            tree=nodes(db)
            for pid in dict.fromkeys(ids):
                try:
                    row,fields,choices,term_text,key=inputs(db,tree,pid,binding.identity(),abstract,recheck=recheck)
                    require(fields["title"].strip() or fields["author_keywords"] or fields.get("abstract"),"缺少题录")
                    require(len(choices)<=100,"请缩小参与分类的领域。")
                    key=digest([key,PROTOCOL,standards,propose])
                    if (not self.available_paper(db,pid,automatic,recheck) or
                            fetch_one(db, "SELECT 1 FROM research_cache WHERE fingerprint=?",(key,))):
                        reuse.append(pid)
                        continue
                    require(not fetch_one(db, """SELECT 1 FROM research_items WHERE fingerprint=?
                            AND state IN ('queued','sending','unknown','invalid','stale','revoked')""",(key,)),
                            "已提交、已收费或待核账")
                    adequate=bool(fields["title"].strip() and (fields["author_keywords"] or len(fields.get("abstract",""))>=30))
                    incomplete=any(node["level"] in (1,2) and key not in choices for key,node in tree.items())
                    wire,codes=encode(tree,choices,fields,uuid.uuid4().hex[:12],standards=standards,
                                      propose=propose and adequate,
                                      has_match=incomplete or bool(local(tree,choices,term_text)["links"]))
                    require(len(wire["candidates"])<=100 and len(dump(wire))<=16000,"请缩减题录或候选后重新报价。")
                    ready.append(dict(paper=pid,rev=row["rev"],fingerprint=key,wire=wire,codes=codes))
                except RequestError as e:
                    blocked.append(dict(paper=pid,reason=e.error["message"]))
            requests=(len(ready)+group-1)//group
            require(requests*rate.maximum<=ceiling,"超出单批上限。")
            body=dict(ready=ready,selected=sorted(set(ids)),version=version(db),group=group,abstract=abstract,
                      protocol=PROTOCOL,standards=standards,propose=propose,recheck=recheck,automatic=automatic)
            budget=self.budget(db,rate)
            token, expires = self.save_quote(db, session, "classify", model, rate, body, ceiling)
        return dict(token=token,binding=model,target=fixed.model_base_url,requests=requests,maximum=requests*rate.maximum,
                    reasoning=reasoning_view(fixed, "Answers"),
                    rate=asdict(rate),budget=budget,papers=body["selected"],expires_at=expires,
                    blocked=blocked,reuse=reuse,items=[r["wire"] for r in ready])

    def confirm(self,session,token,grant=None):
        with connect(self.root, transaction="immediate") as db:
            quote=fetch_one(db, "SELECT * FROM research_quotes WHERE id=? AND session=? AND revoked=0 AND purpose='classify'",(token,session))
            require(quote)
            if grant:
                consent=fetch_one(db, "SELECT * FROM research_grants WHERE token=? AND expires>?",(grant,time.time()))
                require(consent,"自动分析已关闭或授权失效。")
            if (existing := fetch_one(db, "SELECT id FROM research_runs WHERE token=?",(token,))):
                return existing[0]
            body=json.loads(quote["papers"])
            if (automatic := body.get("automatic",False)):
                require(grant and consent["continuous"])
                self.auto.validate(db,consent,*self.auto.conditions(db))
            require(body.get("protocol")==PROTOCOL,"旧分类报价已停用，请重新预览。")
            require(quote["expires"]>=time.time(),"报价已过期，请重新预览。")
            self.quoted_model(quote, explain=True)
            require(body["version"]==version(db),"主题体系已变化，请重新预览。")
            require(body["ready"],"没有待发项。")
            run = db.execute("""INSERT INTO research_runs(kind,status,total,binding,version,token,grant_token)
                VALUES('classify','queued',?,?,?,?,?)""", (len(body["ready"]), quote["binding"], body["version"], token, grant)).lastrowid
            for item in body["ready"]:
                require(self.available_paper(db,item["paper"],automatic,body["recheck"]),"已有可复用的分类建议。")
                if automatic:
                    require(db.execute("UPDATE research_queue SET auto_token=NULL WHERE paper=? AND auto_token=?",
                                       (item["paper"],grant)).rowcount,"该论文不属于已授权的新导入。")
                require(not fetch_one(db, """SELECT 1 FROM research_items WHERE fingerprint=? AND state!='cancelled' AND state!='missing'""",
                                       (item["fingerprint"],)),"相同输入已提交。")
                db.execute("INSERT INTO research_items(run,paper,fingerprint,state) VALUES(?,?,?,'queued')",
                           (run,item["paper"],item["fingerprint"]))
            return run

    def control(self,run,action):
        require(action in ("pause","resume","revoke"))
        with connect(self.root, transaction="immediate") as db:
            row=fetch_one(db, "SELECT * FROM research_runs WHERE id=? AND revoked=0 AND status IN ('queued','paused','running')",(run,))
            require(row)
            require(row["kind"] != "local" or action == "revoke")
            require(action!="resume" or row["status"]=="paused")
            if action=="revoke":
                db.execute("UPDATE research_items SET state='cancelled' WHERE run=? AND state='queued'",(run,))
                db.execute("UPDATE research_quotes SET revoked=1 WHERE id=?",(row["token"],))
            db.execute("UPDATE research_runs SET revoked=?,status=?,generation=generation+1 WHERE id=?",
                       (action=="revoke",{"pause":"paused","resume":"queued","revoke":"cancelled"}[action],run))

    def recover(self):
        with connect(self.root, transaction="immediate") as db:
            db.execute("UPDATE research_calls SET state='unknown' WHERE state='sending'")
            db.execute("UPDATE research_searches SET status='unknown',error='中断，未自动重试' WHERE status='sending'")
            db.execute("UPDATE research_runs SET status='interrupted',error='中断，未自动重试' WHERE kind<>'classify' AND status='running'")
            db.execute("UPDATE research_items SET state='unknown' WHERE state='sending'")
            db.execute("""UPDATE research_grants SET last_error='上次分析中断，扣费结果未知。请先核账，再重新授权。'
                          WHERE continuous=1 AND token IN (SELECT r.grant_token FROM research_runs r
                          JOIN research_items i ON i.run=r.id WHERE i.state='unknown' AND r.status='running')""")
            db.execute("""UPDATE research_runs SET status='paused',error='中断，已发项需核账'
                          WHERE status IN ('queued','running') AND kind='classify' AND
                          (grant_token IS NULL OR grant_token NOT IN (SELECT token FROM research_grants WHERE continuous=1)
                           OR status='running')""")

    @staticmethod
    def checked_paper(db, tree, binding, spec, item):
        paper, *_, key = inputs(db, tree, item["paper"], binding.identity(), spec["abstract"], recheck=spec["recheck"])
        fingerprint = digest([key, PROTOCOL, spec["standards"], spec["propose"]])
        require(fingerprint == item["fingerprint"] and paper["rev"] == item["rev"])
        return paper

    def prepare(self,run):
        with connect(self.root, transaction="immediate") as db:
            row=fetch_one(db, """SELECT q.*,r.grant_token FROM research_runs r JOIN research_quotes q ON r.token=q.id
                WHERE r.id=? AND r.status IN ('queued','running') AND r.revoked=0 AND q.revoked=0""",(run,))
            if not row: return
            if fetch_one(db, "SELECT 1 FROM research_items WHERE run=? AND state='sending'",(run,)):
                return
            if row["grant_token"]:
                grant=fetch_one(db, "SELECT * FROM research_grants WHERE token=? AND expires>?",
                                 (row["grant_token"],time.time()))
                require(grant,"授权已失效。")
                if grant["continuous"]:
                    self.auto.validate(db,grant,*self.auto.conditions(db))
                else:
                    require(grant["instance"] == self.timed_instance(), "主模型思考强度已变化，请重新授权。")
            binding=ModelBinding.model_validate_json(row["binding"])
            settings,rate=self.active(binding)
            spec=json.loads(row["papers"])
            require(spec.get("protocol")==PROTOCOL,"旧分类任务已停用，请重新预览。")
            require(json.loads(row["rate"])==asdict(rate) and version(db)==spec["version"])
            tree=nodes(db)
            queued = set(column(db, "SELECT paper FROM research_items WHERE run=? AND state='queued'", (run,)))
            batch=[]
            for item in spec["ready"]:
                pid=item["paper"]
                if pid not in queued: continue
                try:
                    self.checked_paper(db, tree, binding, spec, item)
                    batch.append(item)
                except RequestError:
                    db.execute("UPDATE research_items SET state='stale' WHERE run=? AND paper=?",(run,pid))
                if len(batch)==spec["group"]: break
            if not batch:
                self.finish(db,run)
                return
            used=scalar(db, "SELECT coalesce(sum(reserve),0) FROM research_calls WHERE run=?",(run,))
            require(used+rate.maximum<=row["ceiling"])
            fingerprint=digest([i["fingerprint"] for i in batch])
            call=self.reserve(db,binding,rate,fingerprint)
            db.execute("INSERT INTO research_calls(id,fingerprint,run,state,reserve) VALUES(?,?,?,'sending',?)",
                       (call,fingerprint,run,rate.maximum))
            db.executemany("UPDATE research_items SET state='sending',call=? WHERE run=? AND paper=?",
                           [(call,run,i["paper"]) for i in batch])
            db.execute("UPDATE research_runs SET status='running',error=NULL WHERE id=?",(run,))
            return settings,rate,call,batch,spec,binding

    @staticmethod
    def finish(db,run):
        counts=dict(db.execute("SELECT state,count(*) FROM research_items WHERE run=? GROUP BY state",(run,)))
        status="queued" if counts.get("queued") else "running" if counts.get("sending") else "succeeded" if set(counts)=={"saved"} else "partial"
        reasons=[text for state,text in (("unknown","结果未知，禁止自动重发"),("invalid","模型返回未通过分类校验"),
                 ("stale","论文或体系已变化，旧结果已过期"),("missing","模型输出缺项，可重新预览遗漏论文")) if counts.get(state)]
        db.execute("""UPDATE research_runs SET done=?,status=CASE WHEN status IN ('cancelled','paused') THEN status ELSE ? END,
             error=?,generation=generation+1 WHERE id=?""",(counts.get("saved",0),status,
             "；".join(reasons) or None,run))

    @staticmethod
    def pause_grant(db, run, reason):
        db.execute("""UPDATE research_grants SET last_error=? WHERE continuous=1 AND
                      token=(SELECT grant_token FROM research_runs WHERE id=?)""", (reason, run))

    async def step(self,run):
        try:
            prepared=self.prepare(run)
        except (RequestError,sqlite3.Error,OSError) as error:
            with connect(self.root) as db:
                message=error.error["message"] if isinstance(error,RequestError) else "账本不可用，请检查额度设置。"
                db.execute("UPDATE research_runs SET status='paused',error=? WHERE id=?",
                           (message,run))
                self.pause_grant(db, run, message)
            return
        if not prepared: return
        settings,rate,call,batch,spec,binding=prepared
        usage=[]
        try:
            result=await self.client.complete(PROMPT,{"items":[i["wire"] for i in batch]},Answers,settings=settings,
                    record_usage=lambda value:usage.append(asdict(value)),partial_field="items",max_output_tokens=rate.output_tokens)
            received=result["items"]
            require(set(result)=={"items"} and isinstance(received,list) and len(received)<=len(batch))
            answers = {}
            for entry in received:
                if isinstance(entry, dict) and isinstance(entry.get("id"), str):
                    answers.setdefault(entry["id"], []).append(entry)
            status="bounded"
        except Exception as error:
            status="unknown"
            failure=MODEL_ERRORS.get(getattr(error,"code",None),"分类请求结果未知，请先核对服务商账单。")
        with connect(self.root, transaction="immediate") as db:
            revoked=scalar(db, "SELECT revoked FROM research_runs WHERE id=?",(run,))
            tree=nodes(db)
            for item in batch:
                pid=item["paper"]
                key=item["fingerprint"]
                tag=item["wire"]["id"]
                if status=="unknown" or revoked:
                    state="unknown" if status=="unknown" else "revoked"
                elif tag not in answers:
                    state="missing"
                else:
                    state="invalid"
                    try:
                        answer, = answers[tag]
                        parsed=decode(answer,item["wire"],item["codes"],tree)
                        if spec["recheck"]:
                            parsed["recheck"]=True
                        state="stale"
                        paper = self.checked_paper(db, tree, binding, spec, item)
                        if version(db) == spec["version"]:
                            db.execute("INSERT INTO research_cache VALUES(?,?,?)",(key,dump(parsed),call))
                            record(db,paper,key,parsed,"model",spec["version"])
                            state="saved"
                    except (KeyError,ValueError,TypeError,RequestError,ValidationError):
                        state="stale" if state=="stale" or version(db)!=spec["version"] else "invalid"
                db.execute("UPDATE research_items SET state=? WHERE run=? AND paper=?",(state,run,pid))
            db.execute("UPDATE research_calls SET state=?,usage=? WHERE id=?",(status,dump(usage),call))
            self.finish(db,run)
            if status == "unknown":
                db.execute("UPDATE research_runs SET error=? WHERE id=?", (failure, run))
                self.pause_grant(db, run, failure)
            elif fetch_one(db, "SELECT 1 FROM research_items WHERE run=? AND state IN ('missing','invalid')", (run,)):
                self.pause_grant(db, run, "模型输出未通过分类校验。请查看任务记录和核账后重新授权。")
        self.ledger.settle(call,status)


    def grant(self,session,token,days):
        require(type(days) is int and 1<=days<=90)
        with connect(self.root, transaction="immediate") as db:
            quote=fetch_one(db, """SELECT * FROM research_quotes WHERE id=? AND session=? AND expires>?
                             AND revoked=0 AND purpose='classify'""",(token,session,time.time()))
            require(quote)
            body=json.loads(quote["papers"])
            require(body.get("protocol")==PROTOCOL,"旧分类报价已停用，请重新预览。")
            require(version(db)==body["version"] and not any(body[k] for k in ("abstract","standards","propose","recheck"))
                    and body["group"]==1 and body["ready"])
            _, _, rate = self.quoted_model(quote)
            require(not self.auto.current(db),"请先在自动分析区关闭持续授权。")
            key=uuid.uuid4().hex
            db.execute("""INSERT OR REPLACE INTO research_grants(id,version,binding,expires,rate,ceiling,token,instance)
                 VALUES(1,?,?,?,?,?,?,?)""",(body["version"],quote["binding"],min(int(time.time()+days*86400),rate.valid_until),
                       quote["rate"],quote["ceiling"],key,self.timed_instance()))
            return key

    def revoke_grant(self):
        with connect(self.root, transaction="immediate") as db:
            self.cancel_grant(db)

    @staticmethod
    def cancel_grant(db,keep_queue=False):
        if keep_queue:
            db.execute("""UPDATE research_queue SET auto_token=(SELECT r.grant_token FROM research_runs r
                JOIN research_items i ON i.run=r.id WHERE i.paper=research_queue.paper AND i.state='queued'
                AND r.grant_token=(SELECT token FROM research_grants)) WHERE paper IN
                (SELECT i.paper FROM research_items i JOIN research_runs r ON r.id=i.run
                 WHERE i.state='queued' AND r.grant_token=(SELECT token FROM research_grants))""")
        else:
            db.execute("UPDATE research_queue SET auto_token=NULL WHERE auto_token IS NOT NULL")
            db.execute("UPDATE import_policy SET auto_token=NULL WHERE auto_token IS NOT NULL")
        db.execute("""UPDATE research_runs SET revoked=1,status='cancelled',generation=generation+1
                    WHERE grant_token IS NOT NULL AND status IN ('queued','paused','running')
                    AND NOT (grant_token IN (SELECT token FROM research_grants WHERE continuous=1)
                             AND EXISTS(SELECT 1 FROM research_items WHERE run=research_runs.id AND state='sending'))""")
        db.execute("DELETE FROM research_grants")
        db.execute("""UPDATE research_items SET state='cancelled' WHERE state='queued' AND run IN
                     (SELECT id FROM research_runs WHERE revoked=1)""")

    def automatic(self,ids,key):
        with connect(self.root) as db:
            grant=fetch_one(db, "SELECT * FROM research_grants WHERE token=? AND expires>?",(key,time.time()))
            if not grant or grant["version"]!=version(db) or not self.ledger:
                return
            require(grant["instance"]==self.timed_instance())
            self.quoted_model(grant)
        session=uuid.uuid4().hex
        quote=self.preview(session,ids,grant["ceiling"])
        if quote["requests"]: return self.confirm(session,quote["token"],key)


    def task_quote(self,session,purpose,fields,ceiling):
        require(purpose in ("filter","reference") and fields)
        binding=self.catalog.role_choices()["primary"]
        fixed,rate=self.active(binding)
        require(type(ceiling) is int and rate.maximum<=ceiling)
        with connect(self.root, transaction="immediate") as db:
            key=digest([self.library(db),purpose,fields,binding.identity(),"v1"])
            if fetch_one(db, "SELECT 1 FROM research_calls WHERE fingerprint=?", (key,)):
                cached=fetch_one(db, "SELECT result FROM research_cache WHERE fingerprint=?",(key,))
                require(cached,"该请求已提交，请先核账。")
                return dict(reused=True,result=json.loads(cached[0]),requests=0)
            token, _ = self.save_quote(db, session, purpose, binding.model_dump(), rate, {"key":key,"fields":fields}, ceiling)
        return dict(token=token,target=fixed.model_base_url,model=binding.model,rate=asdict(rate),fields=fields,requests=1,
                    reasoning=reasoning_view(fixed, purpose))

    async def task_send(self,session,token,purpose,prompt,schema,validate):
        with connect(self.root, transaction="immediate") as db:
            q=fetch_one(db, """SELECT * FROM research_quotes WHERE id=? AND session=? AND expires>? AND revoked=0
                            AND purpose=?""",(token,session,time.time(),purpose))
            require(q)
            body=json.loads(q["papers"])
            key=body["key"]
            require(not fetch_one(db, "SELECT 1 FROM research_calls WHERE fingerprint=?",(key,)))
            binding, settings, rate = self.quoted_model(q)
            call=self.reserve(db,binding,rate,key)
            run=db.execute("""INSERT INTO research_runs(kind,status,total,binding,version,token)
                 VALUES(?,'running',1,?,?,?)""",(purpose,q["binding"],version(db),token)).lastrowid
            db.execute("INSERT INTO research_calls(id,fingerprint,run,state,reserve) VALUES(?,?,?,'sending',?)",
                       (call,key,run,rate.maximum))
        usage=[]
        try:
            raw=await self.client.complete(prompt,body["fields"],schema,settings=settings,
                    record_usage=lambda u:usage.append(asdict(u)),max_output_tokens=rate.output_tokens)
            output=validate(schema.model_validate(raw),body["fields"])
            status="bounded"
        except Exception:
            status="unknown"
        with connect(self.root, transaction="immediate") as db:
            db.execute("UPDATE research_calls SET state=?,usage=? WHERE id=?",(status,dump(usage),call))
            if status=="bounded":
                db.execute("INSERT INTO research_cache VALUES(?,?,?)",(key,dump(output),call))
            db.execute("UPDATE research_runs SET status=?,done=? WHERE id=?",
                       ("succeeded" if status=="bounded" else "partial",int(status=="bounded"),run))
        self.ledger.settle(call,status)
        require(status=="bounded","返回无法核实，请核账，未自动重发。")
        return output
