import asyncio
import hashlib
import shutil

import pytest
from test_m1 import FIXTURES
from test_procurement_references import EXPECTED, OECD, SSRN, procurement_source  # noqa: F401

from app import citations
from app import ref_audit as audit
from app import ref_rules as rules
from app.config import Settings
from app.db import connect, initialize
from app.imports import persist
from app.model_client import ModelError, ModelUsage
from app.pdf.document import parse, parse_references


def prepare(root, pdf, merge=None, duplicate=False):
    if not pdf.is_file():
        pytest.skip(f"External PDF fixture missing: {pdf.name}")
    initialize(root)
    data = parse(pdf)
    refs = data["references"]
    if merge:
        a, b = merge
        raw, loc = "", []
        for ref in refs[a:b]:
            if raw:
                raw += " "
            loc.extend(
                x | {"char_from": x["char_from"] + len(raw), "char_to": x["char_to"] + len(raw)}
                for x in ref["locations"]
            )
            raw += ref["raw_citation"]
        refs[a:b] = [refs[a] | {"raw_citation": raw, "locations": loc}]
        if duplicate:
            refs.append(parse_references(pdf)[b - 1])
    with connect(root) as db:
        pid = persist(
            db,
            {
                "original_name": pdf.name,
                "id": -1,
                "sha256": hashlib.sha256(pdf.read_bytes()).hexdigest(),
                "byte_size": pdf.stat().st_size,
            },
            data,
        )
        db.execute("UPDATE papers SET storage_state='ready' WHERE id=?", (pid,))
        citations.prepare(db, db.execute("select * from papers where id=?", (pid,)).fetchone())
    shutil.copyfile(pdf, root / f"pdfs/{pid}.pdf")
    return pid


class Fake:
    def __init__(self, fail=False):
        self.fail, self.stages = fail, []

    async def complete(self, prompt, data, schema, record_usage, max_output_tokens, *, settings=None):
        record_usage(ModelUsage(60, 20, 80, "api"))
        self.stages.append(schema.__name__)
        if schema == rules.Boundaries:
            changes = []
            for r in data["records"]:
                starts = [{"line": n, "anchor": text[:15]} for n, text in r["lines"] if n in r["layoutHints"]]
                margin = r["lines"][0][1].startswith("Downloaded from ")
                if starts or margin:
                    changes.append(
                        {
                            "id": r["id"],
                            "starts": starts,
                            "kind": "margin" if margin else "split",
                            "reason": "复核原文起始行",
                        }
                    )
            return {"checked": [r["id"] for r in data["records"]], "changes": changes}
        if self.fail:
            raise ModelError("MODEL_RATE_LIMITED")
        groups = []
        seen = {}
        for x in data["entries"]:
            if x["citation"] in seen:
                groups.append(
                    {
                        "ids": [seen[x["citation"]], x["id"]],
                        "confirmed": True,
                        "reason": "完整相同",
                        "conflict": "",
                    }
                )
            seen[x["citation"]] = x["id"]
        return {"groups": groups}


def check(db, pid, expected):
    refs = audit.effective(db, pid)
    assert [r["raw_citation"] for r in refs] == [r["raw_citation"] for r in expected]
    assert [rules.locations(r) for r in refs] == [r["locations"] for r in expected]
    if len(expected) == 59:
        assert all(r["raw_citation"].startswith(start) for r, start in zip(refs[23:42], EXPECTED, strict=True))
        assert [rules.locations(r)[0]["page"] for r in refs] == [16] * 24 + [17] * 35
        assert OECD in refs[38]["raw_citation"] and SSRN in refs[39]["raw_citation"]
    if len(expected) == 11:
        a, b = [rules.locations(r)[0] for r in refs[3:5]]
        assert a["page"] == b["page"] == 3 and a["bbox"][0] < b["bbox"][0]
    return len(refs)


def run(root, ids, model):
    settings = Settings(
        root, doi_enabled=False, model_base_url="https://mock.example", model_name="fake", model_api_key="mock"
    )
    audit.submit(settings, audit.Selection(paper_ids=ids))
    worker = audit.Worker(settings, model, None)

    async def work():
        worker.start()
        try:
            for i in range(1200):
                with connect(root) as db:
                    if not db.execute("select 1 from ref_runs where state in ('queued','running')").fetchone():
                        break
                await asyncio.sleep(0.1)
            else:
                pytest.fail("timeout")
        finally:
            await worker.close()

    asyncio.run(work())


def test_batch_resume_undo(tmp_path):
    root = tmp_path / "copy"
    pdf = FIXTURES / "I17-5004.pdf"
    pid = prepare(root, pdf, (3, 5), True)
    p2 = prepare(root, FIXTURES / "1305.7077.pdf")
    fake = Fake(True)
    run(root, [pid, p2], fake)
    with connect(root) as db:
        assert audit.current(db, pid)["state"] == "failed"
        assert not audit.latest(db, pid)
        db.execute("update ref_runs set state='running' where paper_id=?", (pid,))
    fake.fail = False
    run(root, [pid, p2], fake)
    with connect(root) as db:
        check(db, pid, parse_references(pdf))
        check(db, p2, parse_references(FIXTURES / "1305.7077.pdf"))
        report = audit.report(db, pid)
        assert report["merges"] == report["splits"] == 1
        assert fake.stages.count("Boundaries") == 2
    before = list(fake.stages)
    run(root, [pid, p2], fake)
    assert fake.stages == before
    audit.decide(
        root, pid, audit.Decision(version=report["version"], key=report["changes"][-1]["key"], choice="keep")
    )
    with connect(root) as db:
        assert len(audit.effective(db, pid)) == 12
        report = audit.report(db, pid)
    audit.decide(
        root, pid, audit.Decision(version=report["version"], key=report["changes"][0]["key"], choice="keep")
    )
    with connect(root) as db:
        assert [r["raw_citation"] for r in audit.effective(db, pid)] == [
            r["raw_citation"] for r in audit.raw_rows(db, pid)
        ]


def test_stability_and_plos(tmp_path, procurement_source):  # noqa: F811
    root = tmp_path / "copy"
    ids = [prepare(root, procurement_source, (23, 42)), prepare(root, FIXTURES / "pone.0339769.pdf")]
    run(root, ids, Fake())
    with connect(root) as db:
        old = audit.raw_rows(db, ids[0])[0] | {
            "issue_codes_json": '["REFERENCE_BOUNDARY_UNCERTAIN","ORDER_UNCERTAIN"]'
        }
        clean, _ = rules.split_rows([old], [], parse_references(procurement_source), {})
        assert clean[0]["issue_codes_json"] == '["ORDER_UNCERTAIN"]'
        assert check(db, ids[0], parse_references(procurement_source)) == 59
        assert check(db, ids[1], parse_references(FIXTURES / "pone.0339769.pdf")) == 49


def test_boundaries_and_conflicts(tmp_path):
    pid = prepare(tmp_path, FIXTURES / "I17-5004.pdf")
    with connect(tmp_path) as db:
        a, b, c = audit.raw_rows(db, pid)[:3]
    a.update(uid="a", verified_doi="10.2345/abc")
    b = a | {"id": b["id"], "uid": "b"}
    c = a | {"id": c["id"], "uid": "c", "raw_citation": a["raw_citation"] + " arXiv preprint"}
    out, changes = rules.merge_rows(
        [a, b, c],
        [{"ids": pair, "confirmed": True, "reason": "yes", "conflict": ""} for pair in (["a", "b"], ["b", "c"])],
        {},
    )
    assert len(out) == 3 and changes[0]["choice"] == "pending"
    assert any({"a", "c"} <= {x["id"] for x in block["entries"]} for block in rules.compare_batches([a, b, c], 2))
    for anchor in ["missing", "example.org"]:
        r = a | {"raw_citation": "A. 2021. Paper. https://example.org/paper", "locations_json": "[]"}
        with pytest.raises(ValueError):
            rules.split_rows(
                [r],
                [{"id": r["id"], "starts": [{"line": 1, "anchor": anchor}], "reason": "bad", "kind": "split"}],
                [],
                {},
            )
    long = a | {"raw_citation": "a" * 24800, "locations_json": "[]"}
    batches = list(rules.split_batches([long], []))
    assert len(batches) > 2 and batches[0]["records"][0]["lines"][-2:] == batches[1]["records"][0]["lines"][:2]


def test_no_model_then_auto_agent_resume(tmp_path):
    from types import SimpleNamespace

    from app import desktop_tasks
    from app.agent_tasks import AgentWorker

    pid = prepare(tmp_path, FIXTURES / "I17-5004.pdf")
    settings = Settings(tmp_path)
    agent = AgentWorker(tmp_path, None, SimpleNamespace(settings=settings))
    from unittest.mock import AsyncMock

    agent.wait_job = AsyncMock(return_value={"status": "succeeded"})
    with pytest.raises(citations.crossref.CrossrefError):
        asyncio.run(agent.retrieve({"paper_id": pid, "doi_job_id": 1}))
    with connect(tmp_path) as db:
        db.execute("UPDATE research_state SET outbound=1 WHERE paper=?",(pid,))
    asyncio.run(agent.retrieve({"paper_id": pid, "doi_job_id": 1}))
    with connect(tmp_path) as db:
        assert audit.current(db, pid)["state"] == "configuration"
        assert not audit.latest(db, pid)
    assert desktop_tasks.list_tasks(settings, None)["attention"][0]["source"] == "audit"
    model = Fake()
    run(tmp_path, [pid], model)
    assert model.stages == ["Boundaries", "Duplicates"]


def test_manual_group_and_reset(tmp_path):
    pid = prepare(tmp_path, FIXTURES / "I17-5004.pdf", (3, 5), True)
    run(tmp_path, [pid], Fake())
    with connect(tmp_path) as db:
        v = audit.report(db, pid)
    audit.decide(tmp_path, pid, audit.Decision(version=v["version"], choice="reset"))
    with connect(tmp_path) as db:
        assert audit.effective(db, pid)[3]["raw_citation"] == audit.raw_rows(db, pid)[3]["raw_citation"]
        assert len(audit.report(db, pid)["history"]) == 2
        from app import ref_tex

        plan = {"references": parse_references(FIXTURES / "I17-5004.pdf")}
        ref_tex.refresh(db, pid, plan)
        assert len(plan["references"]) == 11
        assert not db.execute("pragma foreign_key_check").fetchall()


def test_inline_sources_keep_separators_and_doi(tmp_path):
    pid = prepare(tmp_path, FIXTURES / "I17-5004.pdf")
    with connect(tmp_path) as db:
        r = audit.raw_rows(db, pid)[0]
    first = "A Jones (2004) A complete title. Science.   "
    second = "B Smith (2006) A different work. Research. https://doi.org/10.2139/ssrn.3867369"
    r.update(
        raw_citation=first + second, locations_json="[]", verified_doi="10.2139/ssrn.3867369", doi_state="verified"
    )
    rows, changes = rules.split_rows(
        [r],
        [{"id": r["id"], "starts": [{"line": 1, "anchor": "B Smith"}], "kind": "split", "reason": "two"}],
        [],
        {},
    )
    assert "".join(x["exact"] for x in rows) == first + second
    assert not rows[0]["verified_doi"] and rows[1]["verified_doi"] == r["verified_doi"]
    assert len(changes) == 1 and changes[0]["cuts"] == [len(first)]


def test_child_doi_only_and_stale_input(tmp_path):
    from types import SimpleNamespace

    from app import ref_tex
    from app.crossref import Result

    pid = prepare(tmp_path, FIXTURES / "I17-5004.pdf", (3, 5))
    settings = Settings(tmp_path, model_base_url="https://mock.example", model_name="mock", model_api_key="fake")
    asked = []

    class MockVerifier:
        async def verify(self, entry):
            asked.append(entry["raw_citation"])
            return Result("verified", "10.1234/" + str(len(asked)), "crossref_direct")

    class Updating(Fake):
        async def complete(self, prompt, data, *a, **kw):
            result = await super().complete(prompt, data, *a, **kw)
            if schema_is_second(data) and self.stages.count("Duplicates") == 1:
                with connect(tmp_path) as db:
                    db.execute(
                        "update paper_references set verified_doi='10.1234/extra',doi_state='verified' where ordinal=1"
                    )
            return result

    def schema_is_second(data):
        return "entries" in data

    model = Updating()
    worker = audit.Worker(settings, model, SimpleNamespace(client=MockVerifier()))
    with connect(tmp_path) as db:
        audit.enqueue(db, pid, settings)
        run1 = audit.current(db, pid)
    asyncio.run(worker.process(run1))
    with connect(tmp_path) as db:
        assert not audit.latest(db, pid)
        run2 = audit.current(db, pid)
        assert run2["id"] != run1["id"]
    asyncio.run(worker.process(run2))
    with connect(tmp_path) as db:
        refs = audit.effective(db, pid)
        assert model.stages == ["Boundaries", "Duplicates", "Duplicates"]
        assert asked == [r["raw_citation"] for r in refs[3:5]]
        assert [r["verified_doi"] for r in refs[3:5]] == ["10.1234/1", "10.1234/2"]
        assert refs[0]["verified_doi"] == "10.1234/extra"
        plan = {"references": parse_references(FIXTURES / "I17-5004.pdf")}
        ref_tex.refresh(db, pid, plan)
        assert (
            len(plan["references"]) == 11
            and plan["references"][3]["source_links"][-1] == "https://doi.org/10.1234/1"
        )


def test_manual_suspect_merge_and_keep(tmp_path):
    pid = prepare(tmp_path, FIXTURES / "I17-5004.pdf", (3, 5), True)

    class Suspect(Fake):
        async def complete(self, *a, **kw):
            data = await super().complete(*a, **kw)
            for g in data.get("groups", []):
                g["confirmed"] = False
            return data

    run(tmp_path, [pid], Suspect())
    for choice, count in [("accept", 11), ("keep", 12)]:
        with connect(tmp_path) as db:
            summary = audit.report(db, pid)
            if choice == "accept":
                assert summary["pending"] == 1 and len(audit.effective(db, pid)) == 12
            proposal = summary["changes"][-1]
        audit.decide(tmp_path, pid, audit.Decision(version=summary["version"], key=proposal["key"], choice=choice))
        with connect(tmp_path) as db:
            assert len(audit.effective(db, pid)) == count
            assert audit.report(db, pid)["pending"] == 0
