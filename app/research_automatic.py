"""Per-library consent and dispatch for newly submitted imports."""

import json
import sqlite3
import time
import uuid
from dataclasses import asdict

from .db import connect, dump, fetch_one, scalar, execute_once
from .errors import RequestError
from .model_client import reasoning_view
from .model_connections import ModelBinding
from .research import active_path, nodes, require
from .research_classification import PROTOCOL
from .research_review import digest, version


class AutomaticAnalysis:
    def __init__(self, gateway):
        self.gateway = gateway
        self.worker = None

    def conditions(self, db):
        gateway = self.gateway
        require(self.worker is not None and not self.worker.done(), "后台分析服务未运行，请重新启动工作台。")
        binding = gateway.primary()
        fixed, rate = gateway.active(binding)
        tree = nodes(db)
        require(any(node["level"] in (1, 2) and active_path(tree, key)
                    for key,node in tree.items()),
                "请先在研究管理中启用可用于分类的主题。")
        budget = gateway.budget(db, rate)
        limits = gateway.ledger.available(binding.connection_id, rate, gateway.library(db), budget)
        plan = dict(binding=binding.model_dump(), target=fixed.model_base_url, rate=asdict(rate),
                    reasoning=reasoning_view(fixed, "Answers"),
                    budget=budget, version=version(db), instance=self.instance(), library=gateway.library(db))
        return plan, limits

    def instance(self):
        base = digest([str(self.gateway.root.resolve()), self.gateway.ledger.identity, PROTOCOL, "continuous-v1"])
        revision = self.gateway.effort_revision()
        return f"{base}:{revision}" if revision else base

    def validate(self, db, grant, plan, limits):
        require(grant["expires"] > time.time(), "自动分析授权已到期，请重新授权。")
        require(grant["instance"] == plan["instance"], "主模型思考设置、本库位置或共享账本已变化，请重新授权。")
        require(grant["version"] == plan["version"], "分类体系已更新，请重新授权。")
        authorized = ModelBinding.model_validate_json(grant["binding"])
        current = ModelBinding.model_validate(plan["binding"])
        require(authorized.identity() == current.identity(), "主模型已变化，请重新授权。")
        require(json.loads(grant["rate"]) == plan["rate"], "费用保护设置已变化，请重新授权。")
        self.check_capacity(plan, limits)
        require(not grant["last_error"], grant["last_error"] or "")

    @staticmethod
    def check_capacity(plan, limits):
        require(limits["remaining"] >= plan["rate"]["maximum"] and limits["requests"] > 0,
                "本库或共享月度额度不足，请检查额度与核账设置。")

    @staticmethod
    def current(db):
        return fetch_one(db, "SELECT * FROM research_grants WHERE continuous=1")

    def status(self, session):
        gateway = self.gateway
        binding = gateway.primary()
        result = dict(session=session, state="off", binding=binding.model_dump() if binding else None,
                      authorization="未授权", pending=0, latest=None, error=None, plan=None, limits=None)
        with connect(gateway.root) as db:
            if (grant := self.current(db)):
                result.update(state="paused", authorization="待核验", expires=grant["expires"])
                result["pending"] = scalar(db, """SELECT
                    (SELECT count(*) FROM research_queue q JOIN papers p ON p.id=q.paper
                     JOIN research_state s ON s.paper=q.paper WHERE q.auto_token=? AND p.archived_at IS NULL
                     AND s.mode='open' AND NOT s.touched AND NOT s.rev) +
                    (SELECT count(*) FROM research_items i JOIN research_runs r ON r.id=i.run
                     WHERE r.grant_token=? AND i.state IN ('queued','sending'))""",
                    (grant["token"],grant["token"]))
            result["latest"] = scalar(db, """SELECT max(c.created) FROM research_calls c JOIN research_runs r
                ON r.id=c.run WHERE r.grant_token IS NOT NULL""")
            try:
                plan, limits = self.conditions(db)
                result.update(plan=plan, limits=limits)
                self.check_capacity(plan, limits)
                result["can_enable"] = True
                if grant:
                    self.validate(db, grant, plan, limits)
                    result.update(state="on", authorization="已授权")
            except RequestError as error:
                result["error"] = error.error["message"]
                if grant:
                    result["authorization"] = "已到期" if grant["expires"] <= time.time() else "已保存，当前暂停"
            except (OSError, sqlite3.Error):
                result["error"] = "无法核验费用账本或 Windows 凭据，请检查模型设置与额度。"
            if result["plan"]:
                result["confirmation"] = digest([session, result["plan"]])
        return result

    def enable(self, session, confirmation):
        gateway = self.gateway
        with connect(gateway.root, transaction="immediate") as db:
            plan, limits = self.conditions(db)
            self.check_capacity(plan, limits)
            require(confirmation == digest([session, plan]), "模型或费用设置已变化，请重新查看并确认。")
            if (previous := self.current(db)):
                try:
                    self.validate(db, previous, plan, limits)
                except RequestError:
                    pass
                else:
                    return
            # Continue unsent imports only when renewal still covers the same data scope and recipient.
            preserve = previous and previous["version"] == plan["version"] and (
                ModelBinding.model_validate_json(previous["binding"]).identity() ==
                ModelBinding.model_validate(plan["binding"]).identity() and
                previous["instance"].split(":")[0] == plan["instance"].split(":")[0])
            gateway.cancel_grant(db, keep_queue=bool(preserve))
            token = uuid.uuid4().hex
            expires = min(int(time.time()) + 30 * 86400, plan["rate"]["valid_until"])
            db.execute("""INSERT INTO research_grants(id,version,binding,expires,rate,ceiling,token,instance,continuous)
                          VALUES(1,?,?,?,?,?,?,?,1)""",
                       (plan["version"],dump(plan["binding"]),expires,dump(plan["rate"]),
                        plan["rate"]["maximum"],token,plan["instance"]))
            if preserve:
                db.execute("UPDATE research_queue SET auto_token=? WHERE auto_token=?", (token,previous["token"]))
                db.execute("UPDATE import_policy SET auto_token=? WHERE auto_token=?", (token,previous["token"]))

    def dispatch(self):
        gateway = self.gateway
        with connect(gateway.root) as db:
            grant = self.current(db)
            if not grant or grant["last_error"]:
                return
            token = grant["token"]
            paper = fetch_one(db, """SELECT q.paper FROM research_queue q JOIN papers p ON p.id=q.paper
                JOIN research_state s ON s.paper=q.paper WHERE q.auto_token=? AND NOT q.pending AND s.mode='open'
                AND NOT s.touched AND NOT s.rev AND p.storage_state='ready' AND p.version_state='ready'
                AND p.archived_at IS NULL ORDER BY q.paper LIMIT 1""", (token,))
            if not paper: return
            try:
                self.validate(db, grant, *self.conditions(db))
            except RequestError:
                return
        session = uuid.uuid4().hex
        quote = gateway.preview(session, [paper[0]], grant["ceiling"], abstract=True, automatic=True)
        if quote["requests"]:
            gateway.confirm(session, quote["token"], token)
        else:
            execute_once(gateway.root, "UPDATE research_queue SET auto_token=NULL WHERE paper=? AND auto_token=?",
                           (paper[0],token))
