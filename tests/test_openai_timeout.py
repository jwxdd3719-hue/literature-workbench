import asyncio
import logging
import json
import sqlite3
from dataclasses import replace
import httpx
import pytest
from app.config import Settings
from app.model_client import ModelClient, ModelError
from app.model_connections import ModelBinding
from app import tex_planning, tex_tasks

SOL = ModelBinding(connection_id="test",version=1,model="gpt-6.2-sol")


def test_per_call_connection_and_no_timeout_replay(tmp_path, caplog):
    caplog.handler.setLevel(logging.WARNING)
    logger = logging.getLogger('workbench')
    logger.addHandler(caplog.handler)
    seen = []
    def transport(request):
        seen.append(request.extensions["timeout"])
        raise httpx.ReadTimeout("mock",request=request)

    async def run():
        client = ModelClient(Settings(tmp_path),httpx.MockTransport(transport))
        actual = Settings(tmp_path,model_name=SOL.model,model_base_url="https://api.openai.com/v1",
                          model_api_key="secret-fixture")
        try:
            with pytest.raises(ModelError) as err:
                await client.complete("private-marker",{},tex_planning.TranslationOutput,
                                      settings=actual,partial_field="segments")
            assert err.value.code=="MODEL_TIMEOUT" and not err.value.automatic
            assert len(seen)==1 and seen[0]["read"]==300 and seen[0]["connect"]==15
            assert "phase=read" in caplog.text
            assert "private-marker" not in caplog.text and "secret-fixture" not in caplog.text
            for cfg in (replace(actual,model_base_url="https://test.invalid/v1"),
                        replace(actual,model_read_timeout=9,model_total_timeout=12)):
                with pytest.raises(ModelError):
                    await client._send(cfg,{},True)
            assert [s["read"] for s in seen]==[300,60,9]
        finally:
            await client.close()
    try:
        asyncio.run(run())
    finally:
        logger.removeHandler(caplog.handler)


def test_implicit_reasoning_batch_size():
    assert tex_planning.batch_target(SOL)==tex_planning.batch_target(SOL.model_copy(update={"reasoning_effort":"low"}))==720


def test_review_timeout_shrinks_only_affected_batch():
    with sqlite3.connect(":memory:") as db:
        db.execute("create table tex_usage(task_id,error_code,scope_json,binding_json,phase)")
        db.execute("create table tex_partial_fragments(task_id,item_id)")
        items=[dict(id=str(i),source="example",chapter=1) for i in range(4)]
        def groups():
            return tex_tasks.planned_batches(db,1,items,SOL,{})
        assert len(groups())==1
        db.execute("insert into tex_usage values(1,'MODEL_TIMEOUT',?,?,'final_review')",
                   (json.dumps([i["id"] for i in items]),tex_tasks.binding_json(SOL)))
        assert len(groups())==1
        db.execute("insert into tex_usage values(1,'MODEL_TIMEOUT',?,?,'review')",
                   (json.dumps([i["id"] for i in items]),tex_tasks.binding_json(SOL)))
        batches=groups()
        assert len(batches)>=2
        assert [i for batch,_ in batches for i in batch]==items
        assert all(target==360 for _,target in batches)


def test_chapter_translation_and_review_have_separate_budgets():
    with sqlite3.connect(":memory:") as db:
        db.execute("create table tex_usage(task_id,error_code,scope_json,binding_json,phase)")
        db.execute("create table tex_partial_fragments(task_id,item_id)")
        items=[dict(id=f"{ch}-{i}",source="text "*110,chapter=ch,subsection=int(i>2))
               for ch,n in [(1,24),(2,71)] for i in range(n)]
        db.execute("insert into tex_usage values(1,'MODEL_TIMEOUT',?,?,'review')",
                   (json.dumps([items[0]["id"]]),tex_tasks.binding_json(SOL)))
        for binding in (SOL,SOL.model_copy(update={"reasoning_effort":"low"})):
            groups=tex_tasks.planned_batches(db,1,items,binding)
            assert [len(g) for g,_ in groups] == [24,35,36]
            assert [i for g,_ in groups for i in g] == items
            assert all(len({i["chapter"] for i in g})==1 for g,_ in groups)
        assert len(tex_tasks.planned_batches(db,1,items,SOL,{}))>3
        db.execute("insert into tex_partial_fragments values(1,?)",(items[1]["id"],))
        groups=tex_tasks.planned_batches(db,1,items,SOL)
        assert [len(g) for g,_ in groups][:3]==[1,1,22]
