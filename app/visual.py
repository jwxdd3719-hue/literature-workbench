"""Per-library physical-page workflow. Only an in-memory quote can authorize a new run."""
import asyncio
import json
import time
from io import BytesIO
from zipfile import BadZipFile, ZipFile
from uuid import uuid4
from typing import Literal

import httpx
from .release_info import VERSION
from pydantic import BaseModel, Field

from . import library, paragraph_review as pr
from .prose import restore,TEXT_PAGE
from .db import connect,dump, fetch_all, fetch_one, scalar, execute_once, fetch_dicts
from .errors import RequestError, invalid_if
from .model_client import ModelError,unique_object
from .translation_trace import build_id,safe as log_name
from .visual_input import cost,Caps,defaults,decide,digest,PAGE,REVIEW,PDF_LOCK,fitz
from . import compile_repair
from .pdf.visual_tex import CompileFailure, validate,artifact,compile_pdf,safe,combine,typeset_fragment

class Options(BaseModel):
    action: Literal["generate","trial","draft","both","review","retry","redo","unknown"]
    pages: list[int]=[]
    mode: Literal["auto","image","pdf"]="auto"
    review_mode: Literal["paragraph","auto","image","pdf"]="paragraph"
    parallel: bool=True
    dpi: Literal[180,240]=180
    terms: str=Field("",max_length=4000)
    limit: float|None=Field(None,gt=0,allow_inf_nan=False)

def error(msg):
    return RequestError(409,"VISUAL",msg)

def require(check,msg):
    if not check: raise error(msg)

def load(root,pid):
    with connect(root) as db:
        paper=library.find_paper(db,pid)
        if (result := fetch_one(db, "SELECT state FROM visual_jobs WHERE paper=?",(pid,))):
            state=json.loads(result[0])
            require(state["sha"]==paper["sha256"],"原件已变更，请另建文献版本")
            return state
        return dict(pid=pid,sha=paper["sha256"],generation=0,status="未开始",terms="",draft=None,review=None,
                    rows=[dict(page=n,state="未发送",rev=0) for n in range(1,paper["page_count"]+1)])

def original(root,s):
    _,file=library.pdf_location(root,s["pid"])
    require(file.resolve().is_relative_to(root.resolve()),"原件路径无效")
    data=file.read_bytes()
    require(digest(data)==s["sha"],"原件摘要已变化，请核对文件")
    return data

def save(db,s):
    s["generation"]+=1
    db.execute("INSERT INTO visual_jobs VALUES(?,?,?) ON CONFLICT(paper) DO UPDATE SET generation=excluded.generation,state=excluded.state",
               (s["pid"],s["generation"],dump(s)))

def event(db,s,page,what,**fields):
    db.execute("INSERT INTO visual_events(paper,token,page,event,details) VALUES(?,?,?,?,?)",
               (s["pid"],s.get("token"),page,what,dump(dict(build=build_id(),release=VERSION,**fields))))

def history(db,s,label,version=None):
    db.execute("INSERT INTO visual_versions(version,paper,label,snapshot) VALUES(?,?,?,?)",
               (version or uuid4().hex,s["pid"],label,dump(s)))

def context(s,n,scope):
    prev=s["rows"][n-2] if n>1 and n-1 in scope else None
    ctx=dict(page=n,manual=s["terms"],previous=None,terms=[])
    if prev and prev["state"]=="已完成" and prev["data"]["blocks"]:
        b=prev["data"]["blocks"][-1]
        ctx["previous"]=dict(id=b["id"],rev=prev["rev"],carry=prev["data"].get("carry",{}))
        for row in reversed(s["rows"][:n-1]):
            if row["page"] not in scope or row["state"]!="已完成": break
            for term in row["data"].get("terms",[]):
                if term not in ctx["terms"] and len(dump(ctx["terms"]+[term]).encode())<3000: ctx["terms"].append(term)
        require(len(dump(ctx["previous"]).encode())<=6000,"上页衔接过长，请编辑后继续")
    return ctx

def review_context(s):
    d=s["draft"]
    require(d and d["complete"] and all(all(i["range"]) for i in d["index"]),"需先生成完整初稿和定位索引，请修复后重编")
    return dict(snapshot=d["version"],index=[],manual=s["terms"],original=d["scope"],
                warnings=d["warnings"],
                notes=[dict(page=r["page"],terms=r["data"].get("terms",[]),uncertain=r["data"].get("uncertain",[]),
                            context=r.get("warning"),manual=r.get("locked",False)) for r in s["rows"] if r["page"] in d["scope"]])


def review_material(root,s,data):
    """Check the stored TeX snapshot, exposing only editable fragments in print order."""
    ctx=review_context(s)
    draft=s["draft"]
    path=artifact(root,s["pid"],draft["version"])/"source.zip"
    require(path.is_file() and path.resolve().is_relative_to(root.resolve()),"初稿 TeX 源包不可用，请仅重编译")
    raw=path.read_bytes()
    require(digest(raw)==draft["source"],"初稿 TeX 源包已变化，请仅重编译")
    try:
        with ZipFile(BytesIO(raw)) as z:
            main=z.read("main.tex").decode("utf8").replace("\r\n","\n")
            assets=set(z.namelist())
    except (BadZipFile,KeyError,UnicodeError,RuntimeError):
        raise error("TeX 源包损坏，请仅重编译") from None
    blocks,_=combine([s["rows"][n-1] for n in draft["scope"]])
    require(len(blocks)==len(draft["index"]),"TeX 段落数已变化，请仅重编译")
    cursor=main.index(r"\begin{document}")+len(r"\begin{document}")
    for block,entry in zip(blocks,draft["index"]):
        require(all(block[k]==entry[k] for k in ("id","page","rev","locked")),"初稿索引已变化，请仅重编译")
        text=block["tex"].replace("\r\n","\n")
        # Match only the exact saved text or its deterministic local layout.
        variants={text,typeset_fragment(text)}
        start,size=min(((pos,len(t)) for t in variants if (pos:=main.find(t,cursor))>=0),default=(-1,0))
        require(start>=0 and start+size<=main.rfind(r"\end{document}"),"初稿 TeX 正文与修订不一致，请仅重编译")
        cursor=start+size
        item={k:entry[k] for k in ("id","page","rev","locked")}
        item.update(role=block["role"],tex=text)
        if block["id"]+".png" in assets:item["original_crop"]=True
        if block.get("inline") or block.get("join")=="continue":item["continued"]=True
        if entry.get("sources"):item["sources"]=entry["sources"]
        ctx["index"].append(item)
    return [("original",ctx["original"],data)],ctx


def check_review(ctx,obj):
    ids=[b["id"] for b in ctx["index"]]
    require_pages=obj["original"]==ctx["original"] and all(type(n) is int for n in obj["original"])
    invalid_if(obj["snapshot"]!=ctx["snapshot"] or not require_pages or obj["checked"]!=ids, "未完整覆盖")
    targets={b["id"]:b for b in ctx["index"]}
    seen=set()
    invalid_if(type(obj["changes"])!=list or type(obj["uncertain"])!=list, "终审格式")
    for c in obj["changes"]:
        k=c["id"]
        if k in seen or type(c["rev"])!=int or targets[k]["rev"]!=c["rev"] or c["op"] not in ("replace","before","after","delete") or not isinstance(c["reason"],str):
            raise ValueError("终审引用错误")
        c["locked"]=targets[k]["locked"]
        invalid_if(c["op"]!="delete" and not safe(c["tex"]).strip(), "空白修订")
        seen.add(k)
    return obj

def select_pages(s, o):
    all_pages=list(range(1, len(s["rows"])+1))
    scope=sorted(set(o.pages)) or all_pages
    require(scope and set(scope)<=set(all_pages),"请核对物理页码")
    if o.action in ("trial","redo","unknown"): require(len(scope)==1,"请只选一个原页")
    if o.action=="both" and any(s["rows"][n-1]["state"] not in ("未发送","已完成") for n in scope):
        raise error("范围内有异常或跳过页。请先修复，或仅生成初稿并估算")
    if o.action=="review":
        require(s["draft"],"没有逐页初稿，请先生成初稿")
        scope=s["draft"]["scope"]
        require(o.terms==s["terms"],"直审需沿用初稿术语")
        return o, scope, []
    if o.action == "generate":
        # Resume incomplete work. Only an explicit new run after completion retranslates pages.
        complete = (s.get("draft") or {}).get("complete") and s["draft"].get("scope") == all_pages
        selected = [r["page"] for r in s["rows"] if not r.get("locked")
                    and (complete or r["state"] != "已完成")]
        return o, all_pages, selected
    selected=[]
    for n in scope:
        row=s["rows"][n-1]
        if o.action in ("redo","unknown"):
            require(not row.get("locked"),"人工校订已锁定，请先手动解锁")
            require((o.action=="unknown")==(row["state"]=="结果未知"),"结果未知页须单独核账并重新授权")
        elif row["state"]!=("需要处理" if o.action=="retry" else "未发送"): continue
        selected.append(n)
    if s["terms"]!=o.terms and any(r["state"]=="已完成" for r in s["rows"]):
        require(o.action!="both","人工术语已变更。请先生成初稿并核对复用页，再单独终审")
    require(selected or o.action in ("both","review"),"该范围没有可发页。已完成页可仅重编，异常页请选择重试或指定重译")
    if o.action=="both" and not selected:
        require(not s.get("review"),"已有终审建议，请查看或明确选择对初稿重新终审")
        if (s.get("draft") or {}).get("complete") and s["draft"]["scope"]==scope:
            o=o.model_copy(update={"action":"review"})
    return o, scope, selected


def estimate_cost(plan, limit):
    for role,p in plan["profiles"].items():
        cap=Caps(**p["spec"])
        entries=list(plan["pages"].values()) if role=="translation" else plan["review"].get("entries",[plan["review"]])
        p["estimate"]=sum(x["tokens"] for x in entries)
        p["reserve"]=sum(x.get("output",cap.output) for x in entries)
        p["cost"]=None if None in (cap.input_price,cap.output_price) else round(sum(cost(p,x["tokens"],x.get("output",cap.output)) for x in entries),6)
        if limit is not None: require(p["cost"] is not None,"请在翻译设置填写输入和输出费率再设置限额")
    if limit is not None: require(sum(p["cost"] for p in plan["profiles"].values())<=limit,"预计超出费用限额，请缩小范围或调整预算")


def settle_pages(state):
    """A cancelled or interrupted request must never be retried implicitly."""
    for row in state["rows"]:
        if row["state"] == "等待发送":
            row["state"] = row.pop("before", "未发送")
        elif row["state"] in ("已发送", "等待响应"):
            row["state"] = "结果未知"
        elif row["state"] in ("已收到响应", "已保存"):
            row["state"] = "需要处理"
    state["running"] = False
    state.pop("sent", None)


async def collect_batch(calls):
    """Drain all in-flight receipts before propagating the first failure."""
    results = await asyncio.gather(*calls, return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException): raise result
    return results


class Visual:
    def __init__(self,root,catalog,settings,transport):
        self.root,self.catalog,self.settings,self.transport=root,catalog,settings,transport
        self.quotes={}
        self.tasks={}
        self.waiting={}
        self.halt=set()
        self.closed=False

    def recover(self):
        with connect(self.root) as db:
            for row in fetch_all(db, "SELECT state FROM visual_jobs"):
                s=json.loads(row[0])
                if not s.get("running"):
                    if s.get("draft") and s["status"].endswith(("终审建议待确认", "未完成终审", "修改后未再送审")):
                        s["status"] = "译文 PDF 已生成" if s["draft"]["complete"] else "部分译文已生成"
                        save(db, s)
                    continue
                settle_pages(s)
                db.execute("UPDATE visual_calls SET state='结果未知' WHERE token=? AND state IN ('已发送','等待响应')",(s["token"],))
                s["status"]="任务已中断，可继续翻译"
                event(db,s,0,"重启撤销授权")
                save(db,s)

    async def close(self):
        self.closed=True
        self.quotes.clear()
        for pid in list(self.tasks): self.stop(pid)
        await asyncio.gather(*list(self.tasks.values()),return_exceptions=True)

    def stop(self,pid):
        self.halt.add(pid)
        for wait in list(self.waiting.get(pid,{}).values()): wait.cancel()

    def binding(self,role):
        b=self.catalog.role_choices()[role]
        require(b,"请先在设置中绑定所需模型")
        try: cfg=self.catalog.resolve_primary(b,self.settings())
        except ModelError: raise error("连接已变更或缺少凭据，请在设置中重新绑定") from None
        base=cfg.model_base_url.rstrip("/")
        key=digest([b.identity(),base,"chat/completions"])
        row=execute_once(self.root, "SELECT spec FROM visual_caps WHERE identity=?",(key,))
        spec=Caps.model_validate_json(row[0]) if row else defaults(base,b.model)
        return dict(key=key,base=base,model=b.model,version=b.version,spec=spec.model_dump()),cfg

    async def generate(self, pid):
        state = load(self.root, pid)
        require(not state.get("running"), "已有翻译任务运行中")
        with connect(self.root) as db:
            paper = library.find_paper(db, pid)
            keywords = json.loads(paper["author_keywords_json"])
            translated = json.loads(paper["author_keywords_zh_json"])
        terms = state["terms"]
        if not terms and len(keywords) == len(translated):
            terms = "\n".join(f"{a} → {b}" for a, b in zip(keywords, translated) if a and b)[:4000]
        quote = await self.prepare_quote(pid, Options(action="generate", terms=terms))
        require(state["generation"] == quote["plan"]["generation"], "任务已改变，请刷新")
        self.submit(pid, quote["token"])

    async def prepare_quote(self, pid, options):
        try:
            plan = await asyncio.to_thread(self.quote, pid, options)
        except ValueError as exc:
            raise error(str(exc)) from None
        now = time.monotonic()
        self.quotes = {k: item for k, item in self.quotes.items() if item[1] > now}
        token = uuid4().hex
        self.quotes[token] = (pid, now + 600, plan)
        return {"token": token, "plan": plan}

    def quote(self,pid,o):
        s=load(self.root,pid)
        require(not s.get("running"),"已有任务运行，请等待或停止")
        data=original(self.root,s)
        o, scope, selected = select_pages(s, o)
        selected_set, scope_set = set(selected), set(scope)
        plan=dict(generation=s["generation"],sha=s["sha"],scope=scope,options=o.model_dump(),pages={},profiles={},
                  calls=len(selected)+int(o.action in ("both","review")),prompts=[digest(PAGE),digest(REVIEW),digest(TEXT_PAGE)])
        plan["parallelism"]=3 if o.parallel else 1
        plan["reuse"], plan["excluded"] = [], []
        for n in scope:
            if n not in selected_set:
                key = "reuse" if s["rows"][n-1]["state"] == "已完成" else "excluded"
                plan[key].append(n)
        s["terms"]=o.terms
        if selected:
            p=self.binding("translation")[0]
            plan["profiles"]["translation"]=p
            edges={}
            for n in selected:
                ctx=context(s,n,scope_set)
                request,meta=decide(p,o.mode,[("original",[n],data)],o.dpi,ctx)
                plan["pages"][str(n)]=meta
                if meta["mode"]=="text" and o.parallel:
                    items=json.loads(request["messages"][1]["content"][0]["text"])["paragraphs"]
                    # Avoid using a figure caption or a trailing footnote as the only context.
                    text=" ".join(v for _,v in items if len(v)>70 and not v.startswith(("Figure ","Table ")))
                    edges[n]=(text[:280],text[-340:])
            for n in edges:
                near={}
                if n-1 in edges: near["before"]=edges[n-1][1]
                if n+1 in edges: near["after"]=edges[n+1][0]
                if near:
                    item=plan["pages"][str(n)]
                    extra = len(dump(near).encode()) + 4
                    if item["tokens"] + extra + p["spec"]["output"] <= p["spec"]["context"]:
                        item["near"] = near
                        item["tokens"] += extra
            # Prefer one feasible representation across the entire selection.
            if o.mode=="auto" and {m["mode"] for m in plan["pages"].values()}=={"pdf","image"}:
                for candidate in ("image","pdf") if p["spec"]["prefer_image"] else ("pdf","image"):
                    uniform={}
                    try:
                        for n in selected:
                            _,item=decide(p,candidate,[("original",[n],data)],o.dpi,context(s,n,scope_set))
                            uniform[str(n)]=item|dict(reason=candidate+" 全部选页均可用")
                    except ValueError: continue
                    plan["pages"]=uniform
                    break
        if o.action in ("both","review"):
            p=self.binding("final_review")[0]
            plan["profiles"]["final_review"]=p
            if o.review_mode=="paragraph":
                plan["prompts"].extend(map(digest,(pr.LOCAL,pr.SEAM,pr.LOGIC,pr.GLOBAL)))
                if o.action=="review":
                    _,ctx=review_material(self.root,s,data)
                    items,links,tasks=pr.prepare(s,ctx)
                    entries=[pr.request(p,k,g,s["terms"])[1] for k,g in tasks]
                    final=pr.request(p,"consistency",pr.global_data(items,[]),s["terms"])[1]
                    final["tokens"]+=len(entries)*1500
                    entries.append(final)
                    fingerprint=digest([ctx,items])
                else:
                    # Unknown draft: quote an explicit ceiling on calls. Never exceed it.
                    entries=[dict(tokens=8000,output=min(2048,p["spec"]["output"])) for _ in range(4*len(scope))]
                    entries.append(dict(tokens=6000*len(scope),output=min(3072,p["spec"]["output"])))
                    fingerprint=None
                plan["calls"]+=len(entries)-1
                meta=dict(mode="paragraph",entries=entries,context_sha=fingerprint,
                          reason="分组核对原文段落与中文 TeX，另做一次全文一致性检查；候选修订按实际内容复算")
            else:
                if o.action=="review":
                    docs,ctx=review_material(self.root,s,data)
                    _,meta=decide(p,o.review_mode,docs,o.dpi,ctx,True)
                else:
                    # The TeX does not exist yet. Reserve a per-page allowance and
                    # check the exact source again before the only authorized review.
                    docs=[("original",scope,data)]
                    _,meta=decide(p,o.review_mode,docs,o.dpi,dict(manual=o.terms),True)
                    meta["tokens"]+=len(scope)*p["spec"]["per_page"]
                    meta["reason"]+="；TeX 正文暂按每页预留估算，生成后复算"
                meta["reason"]+="；中文只发 TeX 正文及校对信息"
                if o.action=="review":meta["context_sha"]=digest(ctx)
            plan["review"]=meta
        plan["contexts"]={str(n):context(s,n,scope_set) for n in selected if n-1 not in selected_set}
        estimate_cost(plan, o.limit)
        if o.action == "generate":
            try:
                plan["repair_profile"] = self.binding("final_review")[0]
                plan["repair_attempts"] = compile_repair.ATTEMPTS
            except RequestError:
                pass  # Successful compilations do not require a reviewer.
        with connect(self.root) as db:
            plan["previous_reviews"]=scalar(db, "SELECT count(*) FROM visual_calls JOIN visual_runs USING(token) WHERE paper=? AND page=0",(pid,))
            plan["unknown"]=fetch_dicts(db, """SELECT c.token,page FROM visual_calls c JOIN visual_runs USING(token)
              WHERE paper=? AND c.state='结果未知'""",(pid,))
        return plan

    def current(self,role,plan):
        p,cfg=self.binding(role)
        require(all(plan["profiles"][role][k]==v for k,v in p.items()),"模型或费率已变化，请重新报价")
        return p,cfg

    def submit(self,pid,token):
        with connect(self.root) as db:
            if fetch_one(db, "SELECT 1 FROM visual_runs WHERE token=? AND paper=?",(token,pid)): return
        item=self.quotes.get(token)
        require(item and item[0]==pid and item[1]>time.monotonic() and not self.closed,"授权已过期，请重新报价")
        plan=item[2]
        for role in plan["profiles"]: self.current(role,plan)
        s=load(self.root,pid)
        require(pid not in self.tasks and not s.get("running") and s["generation"]==plan["generation"],"任务已改变，请刷新")
        if plan["pages"] or plan.get("repair_profile"):
            with connect(self.root) as db:
                if s["generation"]: history(db,s,"上次工作版本")
        s.update(token=token,estimated=0,running=True,status="等待发送",terms=plan["options"]["terms"])
        for key in plan["pages"]:
            r=s["rows"][int(key)-1]
            r.update(before=r["state"],state="等待发送")
        with connect(self.root) as db:
            db.execute("INSERT INTO visual_runs(token,paper,plan) VALUES(?,?,?)",(token,pid,dump(plan)))
            event(db,s,0,"授权",calls=plan["calls"],upload=0,parse=0,reauthorize=bool(plan["generation"]))
            save(db,s)
        self.quotes.pop(token)
        self.halt.discard(pid)
        self.tasks[pid]=asyncio.create_task(self.run(s,plan))

    async def infer(self,s,n,plan,body,meta,cfg):
        pid,token=s["pid"],s["token"]
        if pid in self.halt or self.closed: raise error("已停止")
        role="translation" if n>0 else "final_review"
        self.current(role,plan)
        repairing = meta["mode"] == "tex_repair"
        cap=Caps(**plan["profiles"][role]["spec"])
        if cap.input_price is not None and cap.output_price is not None:
            reserved=cost(plan["profiles"][role],meta["tokens"],meta.get("output",cap.output))
            total=s.get("estimated",0)+reserved
            limit=plan["options"].get("limit")
            require(limit is None or total<=limit,"复算超出本次费用限额，已暂停，请重新报价")
            s["estimated"]=total
        raw=dump(body).encode()
        fp=digest(raw)
        r=s["rows"][n-1] if n>0 else {}
        started=time.monotonic()
        with connect(self.root) as db:
            db.execute("INSERT INTO visual_calls VALUES(?,?,?,'等待响应',NULL,NULL)",(token,n,fp))
            event(db,s,n,"已发送",attempt=1,mode=meta["mode"],model=log_name(cfg.model_name),fingerprint=fp)
            event(db,s,n,"等待响应",input_estimate=meta["tokens"],output_budget=meta.get("output",cap.output),upload=0,parse=0)
            if n>0: r.update(state="等待响应",call=token)
            elif n==0: s["review_call"]=token
            s.update(status=(f"审核 Agent 修复 TeX · 第 {-n} 轮" if repairing else f"原页 {n}" if n>0 else f"分段审校 {-n}" if n<0 else "全文终审")+" · 等待响应",sent=time.time())
            save(db,s)
        base=cfg.model_base_url.rstrip("/")
        if base=="https://api.openai.com": base+="/v1"
        result=None
        state="结果未知"
        reason="连接中断，请先核账"
        try:
            async with httpx.AsyncClient(transport=self.transport,trust_env=False,follow_redirects=False,timeout=300) as client:
                wait=asyncio.create_task(client.post(base+"/chat/completions",content=raw,
                    headers={"Authorization":"Bearer "+cfg.model_api_key,"Content-Type":"application/json"}))
                self.waiting.setdefault(pid,{})[n]=wait
                result=await asyncio.wait_for(wait,600)
                if result.status_code==200: state="已收到响应"
                elif result.status_code in (400,401,402,403,404,413,422,429):
                    state="需要处理"
                    reason={401:"认证失败",403:"无权限",402:"余额不足",429:"限流或额度不足"}.get(result.status_code,"接口或容量错误")
                else: reason="服务异常，请先核账"
        except (TimeoutError,httpx.TimeoutException): reason="请求超时，请先核账"
        except asyncio.CancelledError: reason="已停止等待，请先核账"
        except Exception: pass
        finally:
            pending=self.waiting.get(pid,{})
            pending.pop(n,None)
            if not pending:self.waiting.pop(pid,None)
        receipt=dict(ms=round(1000*(time.monotonic()-started)),http=result.status_code if result is not None else None)
        with connect(self.root) as db:
            db.execute("UPDATE visual_calls SET state=?,response=?,receipt=? WHERE token=? AND page=?",
                       (state,result.content if state=="已收到响应" else None,dump(receipt),token,n))
            r["state"]=state
            event(db,s,n,state,**receipt)
            save(db,s)
        if state!="已收到响应":
            if n>0: r["warning"]=reason
            raise error(("TeX 修复请求" if repairing else "初稿可读，终审" if n<=0 else "")+state+" · "+reason)
        env=result.json(object_pairs_hook=unique_object)
        usage=env.get("usage") or {}
        counts={k:v for k,v in usage.items() if k in ("prompt_tokens","completion_tokens","total_tokens") and type(v)==int and v>=0}
        reasoning=(usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
        if type(reasoning)==int and reasoning>=0: counts["reasoning_tokens"]=reasoning
        if cap.input_price is not None and cap.output_price is not None and {"prompt_tokens","completion_tokens"}<=counts.keys():
            counts["estimated_usd"]=cost(plan["profiles"][role],counts["prompt_tokens"],counts["completion_tokens"])
        with connect(self.root) as db:
            event(db,s,n,"已保存",**counts)
            db.execute("UPDATE visual_calls SET state='已保存',receipt=? WHERE token=? AND page=?",(dump(receipt|counts),token,n))
            r["state"]="已保存"
            save(db,s)
        choice,=env["choices"]
        invalid_if(choice["finish_reason"]!="stop", "截断")
        obj=json.loads(choice["message"]["content"],object_pairs_hook=unique_object)
        json.dumps(obj,ensure_ascii=False,allow_nan=False).encode("utf8")
        return obj


    async def paragraph_check(self,s,plan,ctx,p,cfg):
        items,links,tasks=pr.prepare(s,ctx)
        quote=plan["review"]
        require(len(tasks)+1<=len(quote["entries"]),"分组数超出授权，初稿已保存，请单独估算终审")
        if quote["context_sha"]:
            require(digest([ctx,items])==quote["context_sha"],"原译内容已变化，请重新估算")
        requests=[pr.request(p,kind,group,s["terms"]) for kind,group in tasks]
        pr.request(p,"consistency",pr.global_data(items,[]),s["terms"])
        width=plan["parallelism"]
        results=[]
        for pos in range(0,len(tasks),width):
            results.extend(await collect_batch(
                self.infer(s, -i-1, plan, *requests[i], cfg)
                for i in range(pos, min(pos+width, len(tasks)))
            ))
        proposals,warnings=pr.candidates(items,links,tasks,results)
        final=pr.request(p,"consistency",pr.global_data(items,proposals),s["terms"])
        decision=await self.infer(s,0,plan,*final,cfg)
        return pr.finish(ctx,items,links,proposals,warnings,decision)

    async def repair_compile(self, s, data, rows, plan, failure):
        profile = plan.get("repair_profile")
        if not profile:
            raise error("编译失败，译文已保留。请绑定全文终审模型后重试。")
        request_plan = dict(plan, profiles={"final_review": profile})
        seen = set()
        for attempt in range(1, plan["repair_attempts"] + 1):
            require(not self.closed and s["pid"] not in self.halt, "已停止修复，译文已保留")
            if not failure.diagnostic or not failure.anchors:
                raise failure
            fingerprint = digest(failure.tex)
            require(fingerprint not in seen, "编译修复未取得进展，已停止并保留译文")
            seen.add(fingerprint)
            _, cfg = self.current("final_review", request_plan)
            try:
                body, meta = compile_repair.request(profile, failure, rows)
                with connect(self.root) as db:
                    event(db, s, -attempt, "全文 TeX 修复", attempt=attempt, source=fingerprint,
                          blocks=failure.near, diagnostic=failure.diagnostic.splitlines()[0][:160])
                reply = await self.infer(s, -attempt, request_plan, body, meta, cfg)
                require(not self.closed and s["pid"] not in self.halt, "已停止修复，译文已保留")
                rows = compile_repair.apply(rows, reply)
            except (ValueError, TypeError, AttributeError, KeyError, IndexError) as exc:
                message = str(exc) if isinstance(exc, ValueError) else "响应格式错误"
                raise error("TeX 修复未通过校验，已保留译文。"+message[:120]) from None
            with connect(self.root) as db:
                s["status"] = f"修复后重新编译 · 第 {attempt} 轮"
                save(db, s)
                db.execute("UPDATE visual_calls SET state='已完成' WHERE token=? AND page=?", (s["token"], -attempt))
            try:
                result = await asyncio.to_thread(compile_pdf, self.root, s["pid"], data, rows)
            except CompileFailure as exc:
                failure = exc
                continue
            require(not self.closed and s["pid"] not in self.halt, "已停止修复，译文已保留")
            for row in rows:
                original_row = s["rows"][row["page"]-1]
                if original_row.get("data") != row.get("data"):
                    original_row["data"] = row["data"]
            result["repair_attempts"] = attempt
            with connect(self.root) as db:
                event(db, s, 0, "TeX 修复编译通过", attempts=attempt)
            return result
        raise error(f"自动修复 {attempt} 轮后仍未通过，译文已保留。{failure}")

    async def assemble(self,s,data,scope,changes=None,*,repair_plan=None):
        rows=[s["rows"][n-1] for n in scope]
        args=(self.root,s["pid"],data)
        try:
            d=await asyncio.to_thread(compile_pdf,*args,rows,changes or [])
        except ValueError as e:
            if repair_plan is not None and isinstance(e, CompileFailure):
                d = await self.repair_compile(s, data, rows, repair_plan, e)
            elif changes is not None or "编译失败" not in str(e):
                raise
            else:
                # Diagnose only after a failed full compile. Do not test partial open environments alone.
                failed=False
                for i,row in enumerate(rows):
                    if row["state"]!="已完成": continue
                    if i+1<len(rows) and any(b["join"]=="continue" for b in rows[i+1].get("data",{}).get("blocks",[])): continue
                    if any(b["join"]=="continue" for b in row["data"]["blocks"]): continue
                    try:
                        from tempfile import TemporaryDirectory
                        from pathlib import Path
                        with TemporaryDirectory() as temp:
                            await asyncio.to_thread(compile_pdf,Path(temp),s["pid"],data,[row])
                    except ValueError:
                        row.update(state="需要处理",warning="TeX 编译失败")
                        failed=True
                if not failed: raise
                d=await asyncio.to_thread(compile_pdf,*args,rows)
        d.update(scope=scope,complete=all(r["state"]=="已完成" for r in rows) and not any("替换未应用" in w for w in d["warnings"]))
        if changes is None:
            s.update(draft=d,review=None,final=None)
            label="逐页初稿" if d["complete"] else "缺页草稿"
        else:
            s.update(final=d,applied=changes)
            label="终审终稿"
        if len(scope)!=len(s["rows"]): label="选定范围 · "+label
        s["status"]="译文 PDF 已生成" if d["complete"] else "部分译文已生成，可继续翻译"
        with connect(self.root) as db:
            event(db,s,0,"编译成功",pages=d["pages"],version=d["version"])
            save(db,s)
            history(db,s,label,d["version"])

    async def run(self,s,plan):
        pid=s["pid"]
        opt=plan["options"]
        scope=plan["scope"]
        scope_set=set(scope)
        n=0
        try:
            data=await asyncio.to_thread(original,self.root,s)
            async def translate_page(key,expected,ctx):
                if pid in self.halt: raise error("已暂停")
                n=int(key)
                row=s["rows"][n-1]
                profile,cfg=self.current("translation",plan)
                body,meta=await asyncio.to_thread(decide,profile,expected["mode"],[("original",[n],data)],opt["dpi"],ctx)
                require(meta["files"]==expected["files"],"页面指纹已变化，请重新报价")
                s.update(draft=None,review=None,final=None)
                try:
                    obj=await self.infer(s,n,plan,body,meta,cfg)
                    if meta["mode"]=="text":
                        sent=json.loads(body["messages"][1]["content"][0]["text"])
                        restore(obj,[text for _,text in sent["paragraphs"]],ctx["previous"],meta.get("crops"))
                    validate(obj,n)
                    if not obj["blocks"] and obj.get("blank"):
                        with PDF_LOCK,fitz.open(stream=data,filetype="pdf") as doc:
                            invalid_if(doc[n-1].get_bboxlog(), "非空页被标为空白")
                    invalid_if(any(not b["tex"].strip() and not b.get("crop") for b in obj["blocks"]), "缺少译文")
                    row.update(data=obj,state="已完成",rev=row["rev"]+1,context=digest(ctx),mode=meta["mode"],
                               dependency=ctx["previous"] and {k:ctx["previous"][k] for k in ("id","rev")},
                               warning="缺前页上下文，请在终审核对" if n>1 and not ctx["previous"] and not ctx.get("before") else "")
                    if n<len(s["rows"]) and str(n+1) not in plan["pages"] and s["rows"][n]["state"]=="已完成":
                        s["rows"][n]["warning"]="上游已变化，请核对衔接"
                except (ValueError,TypeError,IndexError,KeyError,AttributeError,RecursionError):
                    row.update(state="需要处理",warning="响应截断、格式或 TeX 异常，已保留回执")
                with connect(self.root) as db:
                    event(db,s,n,row["state"])
                    db.execute("UPDATE visual_calls SET state=? WHERE token=? AND page=?",(row["state"],s["token"],n))
                    save(db,s)
                    # Save just this revision, avoiding quadratic copies of earlier pages.
                    history(db,dict(pid=pid,sha=s["sha"],token=s["token"],row=row),"页修订 "+key)

            # Only contiguous text pages can run together. Visual and review requests
            # retain their ordered dependencies. Drain in-flight receipts before stopping.
            queue=list(plan["pages"].items())
            pos=0
            while pos<len(queue):
                group=[queue[pos]]
                pos+=1
                while (pos<len(queue) and len(group)<plan["parallelism"]
                       and group[-1][1]["mode"]==queue[pos][1]["mode"]=="text"
                       and int(queue[pos][0])==int(group[-1][0])+1
                       and queue[pos][1].get("near",{}).get("before")):
                    group.append(queue[pos])
                    pos+=1
                requests=[]
                for key,expected in group:
                    n=int(key)
                    ctx=context(s,n,scope_set)
                    ctx.update(expected.get("near",{}))
                    if not ctx["previous"] and requests:
                        ctx["terms"]=requests[0][2]["terms"]
                    requests.append((key,expected,ctx))
                await collect_batch(translate_page(*args) for args in requests)
            if pid in self.halt: raise error("已暂停")
            n=0
            if opt["action"]!="review":
                s["status"]="本地连续排版"
                with connect(self.root) as db: save(db,s)
                if opt["action"] == "generate":
                    await self.assemble(s, data, scope, repair_plan=plan)
                else:
                    await self.assemble(s,data,scope if opt["action"] not in ("retry","redo","unknown") else list(range(1,len(s["rows"])+1)))
            if "review" in plan and pid not in self.halt:
                require(s["draft"]["complete"],"缺页草稿可读。请修复异常页并重编后再单独终审")
                docs,ctx=await asyncio.to_thread(review_material,self.root,s,data)
                p,cfg=self.current("final_review",plan)
                if plan["review"]["mode"]=="paragraph":
                    try:
                        checked=await self.paragraph_check(s,plan,ctx,p,cfg)
                    except (ValueError,KeyError,AttributeError,IndexError,TypeError,RecursionError):
                        raise error("初稿已保留，分段或一致性审校未完成，请查看回执和容量") from None
                    s["review"]=checked
                else:
                    body,meta=await asyncio.to_thread(decide,p,plan["review"]["mode"],docs,opt["dpi"],ctx,True)
                    require(meta["files"]==plan["review"]["files"],"原文终审材料已变更")
                    if "context_sha" in plan["review"]:
                        require(digest(ctx)==plan["review"]["context_sha"],"TeX 终审材料已变更，请重新估算")
                    s["review"]=None
                    try:
                        obj=await self.infer(s,0,plan,body,meta,cfg)
                        s["review"]=check_review(ctx,obj)
                    except (ValueError,KeyError,AttributeError,IndexError,TypeError,RecursionError):
                        raise error("初稿可读，终审响应不完整或引用无效，请核对回执") from None
                s["status"]="译文 PDF 已生成"
                with connect(self.root) as db:
                    db.execute("UPDATE visual_calls SET state='已完成' WHERE token=? AND page<=0",(s["token"],))
                    event(db,s,0,"终审建议已保存",count=len(s["review"]["changes"]))
                    history(db,s,"终审建议")
                    save(db,s)
        except RequestError as e: s["status"]=e.error["message"]
        except ValueError as e:
            if s.get("draft") and n==0 and "review" in plan and str(e).startswith(("pdf ","image ")):
                s["status"]="初稿可读，未终审。"+str(e)+" 请重新选择连接单独报价"
            else:
                s["status"]=str(e) if str(e).startswith(("pdf ","image ","编译失败","请安装","未生成","仅支持受限 TeX","TeX 字符","请转义")) else "材料或编译异常，请检查页结果"
        except Exception: s["status"]="本地处理异常，请核对磁盘、编译环境和回执"
        finally:
            self.finish(s,n)

    def finish(self,s,n):
        pid=s["pid"]
        self.tasks.pop(pid,None)
        settle_pages(s)
        with connect(self.root) as db:
            event(db,s,n,"结束",status=s["status"])
            save(db,s)

    async def local(self,pid,body):
        s=load(self.root,pid)
        require(not s.get("running") and pid not in self.tasks and s["generation"]==body.get("generation"),"正在运行或版本变化，请刷新")
        action=body.get("action")
        require(action in ("edit","skip","unlock","compile","apply"),"本地操作无效")
        if action in ("edit","skip","unlock"):
            if action=="edit":
                try: json.dumps(body,allow_nan=False,ensure_ascii=False).encode()
                except ValueError: raise error("编辑内容格式错误") from None
            n=body.get("page")
            require(type(n)==int and 1<=n<=len(s["rows"]),"原页无效")
            r=s["rows"][n-1]
            require(not r.get("locked") or action=="unlock","请先解除人工锁定")
            if action=="edit":
                try: obj=validate(body["data"],n)
                except Exception: raise error("请检查页号、块 ID、衔接和受限 TeX 格式") from None
                r.update(data=obj,rev=r["rev"]+1,state="已完成",locked=True,warning="人工校订")
            elif action=="skip":
                require(r["state"] in ("未发送","需要处理"),"仅可跳过未发或异常页")
                r.update(state="已跳过")
            else: r.update(locked=False,rev=r["rev"]+1)
            if n<len(s["rows"]): s["rows"][n]["warning"]="上游修订已变，请核对衔接"
            s.update(draft=None,review=None,final=None,status="请仅重编译")
            with connect(self.root) as db:
                event(db,s,n,action)
                save(db,s)
                history(db,s,"人工操作 "+str(n))
            return
        changes=None
        scope=list(range(1,len(s["rows"])+1))
        if action=="apply":
            require(s["review"] and s["draft"] and s["review"]["snapshot"]==body.get("version")==s["draft"]["version"],"建议已过期")
            ids=set(body.get("accept",[]))
            changes=[c for c in s["review"]["changes"] if c["id"] in ids and not c["locked"]]
            require(len(changes)==len(ids),"目标被锁定或不存在")
            scope=s["draft"]["scope"]
            if s["review"].get("paragraphs"):
                _,ctx=review_material(self.root,s,original(self.root,s))
                try: changes=pr.materialize(s,ctx,changes)
                except (ValueError,KeyError):raise error("修订内容或位置不一致，请重新核对") from None
        s.update(running=True,status="本地重编译",token=uuid4().hex)
        with connect(self.root) as db: save(db,s)
        async def work():
            try: await self.assemble(s,await asyncio.to_thread(original,self.root,s),scope,changes)
            except Exception: s["status"]="重编失败，已保留旧版，请检查 TeX、磁盘及编译环境"
            finally: self.finish(s,0)
        self.tasks[pid]=asyncio.create_task(work())
