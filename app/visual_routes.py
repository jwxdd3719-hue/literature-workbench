"""HTTP endpoints for page translations. Authorization stays with the library's Visual service."""
import json
from typing import Literal

from fastapi.responses import FileResponse, Response

from .db import connect, execute_once, fetch_dicts
from .errors import RequestError
from .pdf.visual_tex import artifact
from .visual import Options, Visual, load, original, require
from .visual_input import Caps, PDF_LOCK, digest, fitz, raster


def mount(app,api,root,catalog,settings,transport):
    v=Visual(root,catalog,settings,transport)
    app.state.visual=v
    prefix=api+"/visual"
    path=api+"/papers/{pid}/visual"

    @app.get(prefix+"/caps")
    def caps():
        result={}
        for role in ("translation","final_review"):
            try: result[role]=v.binding(role)[0]
            except RequestError: pass
        return result

    @app.put(prefix+"/caps/{role}/{key}")
    async def configure(role:Literal["translation","final_review"],key:str,body:Caps):
        require(v.binding(role)[0]["key"]==key,"连接已改变，请刷新")
        execute_once(root, "INSERT OR REPLACE INTO visual_caps VALUES(?,?)",(key,body.model_dump_json()))
        v.quotes.clear()
        return caps()

    @app.get(prefix)
    def tasks():
        with connect(root) as db:
            return fetch_dicts(db, """SELECT paper, coalesce(nullif(title,''),original_name) title,
                 json_extract(visual_jobs.state,'$.status') status
                 FROM visual_jobs JOIN papers ON paper=papers.id ORDER BY paper DESC""")

    @app.get(path)
    def state(pid: int, progress: bool = False):
        s = load(root, pid)
        if progress and s.get("running"):
            return {
                "running": True, "status": s["status"], "sent": s.get("sent"),
                "rows": [{"page": row["page"], "state": row["state"]} for row in s["rows"]],
            }
        with connect(root) as db:
            s["events"]=fetch_dicts(db, "SELECT * FROM visual_events WHERE paper=? ORDER BY id DESC",(pid,))
            s["versions"]=fetch_dicts(db, "SELECT version,label,created_at FROM visual_versions WHERE paper=? ORDER BY rowid DESC",(pid,))
        return s

    @app.get(path+"/thumbnail/{page}")
    def thumbnail(pid:int,page:int):
        with PDF_LOCK,fitz.open(stream=original(root,load(root,pid)),filetype="pdf") as doc:
            require(1<=page<=len(doc),"页号无效")
            return Response(raster(doc[page-1],64).tobytes("png"),media_type="image/png")

    @app.get(path+"/version/{version}/{kind}")
    def version(pid:int,version:str,kind:Literal["pdf","source","snapshot"]):
        row=execute_once(root, "SELECT snapshot FROM visual_versions WHERE version=? AND paper=?",(version,pid))
        require(row,"历史版本不存在")
        if kind=="snapshot": return json.loads(row[0])
        file=artifact(root,pid,version)/("translation.pdf" if kind=="pdf" else "source.zip")
        require(file.is_file() and file.resolve().is_relative_to(root.resolve()),"版本文件不可用")
        snapshot=json.loads(row[0])
        record=next((t for t in (snapshot.get("draft"),snapshot.get("final")) if t and t["version"]==version),None)
        require(record and digest(file.read_bytes())==record["sha" if kind=="pdf" else "source"],"版本摘要不符，请从备份恢复")
        return FileResponse(file,filename=version+file.suffix)

    @app.get(path+"/raw/{token}/{page}")
    def raw(pid:int,token:str,page:int):
        row=execute_once(root, "SELECT response FROM visual_calls JOIN visual_runs USING(token) WHERE paper=? AND token=? AND page=?",(pid,token,page))
        require(row and row[0],"无可恢复响应")
        return {"response":row[0].decode("utf8","replace")}

    @app.post(path+"/generate", status_code=202)
    async def generate(pid: int):
        await v.generate(pid)
        return {"accepted": True}

    @app.post(path+"/quote")
    async def quote(pid:int,body:Options):
        return await v.prepare_quote(pid, body)

    @app.post(path+"/confirm/{token}")
    async def confirm(pid:int,token:str):
        v.submit(pid,token)
        return {"accepted":True}

    @app.post(path+"/stop")
    async def stop(pid:int):
        v.stop(pid)
        return {}

    @app.post(path+"/local")
    async def local(pid:int,body:dict):
        await v.local(pid,body)
        return {}

