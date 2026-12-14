import asyncio
import json
from zipfile import ZipFile

import httpx
import pytest

from app import compile_repair, db, visual
from app.pdf.visual_tex import artifact
from test_visual import engine, fixture, reply, sample


def test_document_repair(tmp_path):
    fixture(tmp_path, 2)
    service = engine(tmp_path, [])
    state = visual.load(tmp_path, 1)
    broken = r"\begin{cases}a_1 = 1\\ b_2 = 2\end{cases}\tag{13}"
    fixed = r"\[" + broken + r"\]"
    for row in state["rows"]:
        row.update(state="已完成", data=sample(row["page"]), rev=1)
    first = state["rows"][0]["data"]["blocks"][0]
    first.update(role="formula", tex=broken)
    with db.connect(tmp_path) as con:
        visual.save(con, state)
    requests = []

    def respond(req):
        context = json.loads(json.loads(req.content)["messages"][1]["content"][0]["text"])
        requests.append(context)
        return reply({"edits":[{"id":first["id"],"tex":fixed}]})

    service.transport = httpx.MockTransport(respond)
    async def run():
        await service.generate(1)
        await service.tasks[1]
    asyncio.run(run())
    result = visual.load(tmp_path, 1)
    assert result["draft"] and result["draft"]["complete"], result["status"]
    assert len(requests) == 1 and "Missing $" in requests[0]["diagnostic"]
    assert requests[0]["near"][first["id"]] == broken
    tex = requests[0]["main_tex"]
    assert tex.startswith(r"\documentclass") and tex.strip().endswith(r"\end{document}")
    assert "凸性" in tex and broken in tex
    assert result["rows"][0]["data"]["blocks"][0]["tex"] == fixed
    with ZipFile(artifact(tmp_path,1,result["draft"]["version"])/"source.zip") as z:
        assert fixed in z.read("main.tex").decode()


@pytest.mark.parametrize("bad", [r"\input{evil}", "结果是200", "", "删除内容"])
def test_reject_changes(bad):
    rows = [dict(state="已完成",data=dict(blocks=[dict(id="a",tex="结果是100")]))]
    with pytest.raises(ValueError):
        compile_repair.apply(rows, {"edits":[dict(id="a", tex=bad)]})
    assert rows[0]["data"]["blocks"][0]["tex"] == "结果是100"
    rows[0]["locked"] = True
    with pytest.raises(ValueError):
        compile_repair.apply(rows, {"edits":[dict(id="a", tex="结果是$100$")]})


def test_retry_bound_preserves_original(tmp_path, monkeypatch):
    from app.pdf.visual_tex import CompileFailure
    fixture(tmp_path, 1)
    service = engine(tmp_path, [])
    state = visual.load(tmp_path, 1)
    state["rows"][0].update(state="已完成", data=sample(1), rev=1)
    first = state["rows"][0]["data"]["blocks"][0]
    with db.connect(tmp_path) as con:
        visual.save(con, state)
    attempts = []

    def fail(root, pid, data, rows, changes=()):
        (tmp_path/"main.tex").write_text(rows[0]["data"]["blocks"][0]["tex"], encoding="utf8")
        (tmp_path/"main.log").write_text("! Missing $ inserted.", encoding="utf8")
        raise CompileFailure(tmp_path, [dict(anchor="1", id=first["id"], locked=False)])

    def respond(req):
        context = json.loads(json.loads(req.content)["messages"][1]["content"][0]["text"])
        attempts.append(context["main_tex"])
        return reply({"edits":[dict(id=first["id"],tex="{"+context["main_tex"]+"}")]})

    async def run():
        await service.generate(1)
        await service.tasks[1]
    monkeypatch.setattr(visual, "compile_pdf", fail)
    service.transport = httpx.MockTransport(respond)
    asyncio.run(run())
    result = visual.load(tmp_path,1)
    assert len(set(attempts)) == len(attempts) == 3
    assert not result["draft"] and "3 轮" in result["status"]
    assert result["rows"] == state["rows"]
