import json
import time
from pathlib import Path

import httpx
import pymupdf
import pytest
from fastapi.testclient import TestClient

from app.citation_text import doi_key, index_reference, parse_citation
from app.config import Settings
from app.datacite import matched_doi
from app.db import connect
from app.i17_reference_repair import queue_doi_backfill, repair
from app.main import create_app

API = "/api/v1"
SAMPLES = Path(__file__).resolve().parents[1] / "tmp" / "pdfs"
LUONG = "D15-1166.pdf"
JEAN = "P15-1001.pdf"
PLOS = "pone.0339769.pdf"
JEAN_DOI = "10.3115/v1/p15-1001"
JEAN_TITLE = "On Using Very Large Target Vocabulary for Neural Machine Translation"


def test_arxiv_article_title_preserves_question_mark():
    raw = ("Debora Nozza, Federico Bianchi, and Dirk Hovy. 2020. What the [MASK]? Making Sense of "
           "Language-Specific BERT Models. arXiv preprint arXiv:2003.02912.")
    title, _, year, venue, _, _ = parse_citation(raw)
    assert title == "What the [MASK]? Making Sense of Language-Specific BERT Models"
    assert year == 2020
    assert venue == "arXiv preprint arXiv:2003.02912."
LAVIOSA = "10.7202/003424ar"
LAVIOSA_TITLE = "The Corpus-based Approach: A New Paradigm in Translation Studies"


def sample(name):
    path = SAMPLES / name
    if not path.is_file():
        pytest.skip(f"按 README 下载验收用论文 {name}")
    return path


def work(doi, title, author, year, venue=None):
    return {"DOI": doi, "title": [title], "author": [{"family": author}], "issued": {"date-parts": [[year]]},
            "container-title": [venue] if venue else []}


def ok(message):
    return httpx.Response(200, json={"status": "ok", "message": message})


def default_vendor(request):
    if request.url.host == "api.datacite.org":
        return (httpx.Response(200, json={"data": [], "meta": {"total": 0}})
                if request.url.path == "/dois" else httpx.Response(404))
    if request.url.path == "/works/" + JEAN_DOI:
        return ok(work(JEAN_DOI, JEAN_TITLE, "Jean", 2015, "Proceedings of the 53rd Annual Meeting of the Association for Computational Linguistics"))
    if request.url.path == "/works/" + LAVIOSA:
        return ok(work(LAVIOSA, LAVIOSA_TITLE, "Laviosa", 1998, "Meta"))
    if request.url.path == "/works":
        query = request.url.params["query.bibliographic"]
        if query.lower() == (JEAN_TITLE + " Jean 2015").lower():
            return ok({"items": [work(JEAN_DOI, JEAN_TITLE, "Jean", 2015, "ACL"), work(JEAN_DOI.upper(), JEAN_TITLE, "Jean", 2015)]})
        return ok({"items": []})
    return httpx.Response(404)


def settings(root, attempts=1, enabled=True):
    return Settings(root, doi_attempts=attempts, doi_interval=0, doi_enabled=enabled)


def submit(client, path):
    response = client.post(API + "/import-batches", data={"notes":"yes","doi":"yes"}, files={"files": (path.name, path.read_bytes(), "application/pdf")})
    assert response.status_code == 202, response.text
    return response.json()["status_url"]


def wait(client, url, field, active):
    deadline = time.monotonic() + 35
    while time.monotonic() < deadline:
        response = client.get(url)
        assert response.status_code == 200, response.text
        report = response.json()
        if report[field] not in active:
            return report
        time.sleep(.06)
    pytest.fail(f"核验超时：{report}")


def get_batch(client, path):
    return wait(client, submit(client, path), "state", {"queued", "running"})


def lookup(client, paper_id):
    response = client.get(f"{API}/papers/{paper_id}/references")
    assert response.status_code == 200
    return response.json()


def entry(status, title_prefix):
    return next(r for r in status["references"] if (r["title"] or "").lower().startswith(title_prefix.lower()))


def fragment(client, paper_id, ref):
    response = client.get(f"/papers/{paper_id}/reference-fragment")
    assert response.status_code == 200
    return response.text.split(f'id="ref-{ref["id"]}"', 1)[1].split("</li>", 1)[0]


def test_reference_starts_with_accented_author_at_column_break(tmp_path):
    queries = []

    def vendor(request):
        if request.url.host == "api.datacite.org":
            return default_vendor(request)
        assert request.url.path == "/works"
        queries.append(request.url.params["query.bibliographic"])
        return ok({"items": []})

    with TestClient(create_app(settings(tmp_path), crossref_transport=httpx.MockTransport(vendor))) as client:
        paper_id = get_batch(client, sample("I17-5004.pdf"))["files"][0]["paper_id"]
        status = lookup(client, paper_id)
        assert len(status["references"]) == 11
        left = entry(status, "Convolutional Sequence to Sequence Learning")
        right = entry(status, "On using monolingual corpora in neural machine translation")
        assert left["ordinal"] == 4 and right["ordinal"] == 5
        assert left["raw_citation"].endswith("ArXiv e-prints.")
        assert right["raw_citation"].startswith("Çaglar Gülçehre, Orhan Firat,")
        assert right["raw_citation"].endswith("CoRR, abs/1503.03535.")
        assert [left["year"], right["year"]] == [2017, 2015]
        for ref in (left, right):
            assert {location["page"] for location in ref["locations"]} == {3}
            assert ref["raw_doi"] is None and ref["doi_state"] == "not_found" and ref["doi_url"] is None
            assert f"/papers/{paper_id}/pdf-view/3" in fragment(client, paper_id, ref)
        assert max(loc["bbox"][2] for loc in left["locations"]) < min(loc["bbox"][0] for loc in right["locations"])
        assert "Convolutional Sequence to Sequence Learning Gehring 2017" in queries
        assert "On using monolingual corpora in neural machine translation Gülçehre 2015" in queries


def test_repair_existing_i17_scopes_doi_work(tmp_path):
    with TestClient(create_app(settings(tmp_path, enabled=False))) as client:
        paper_id = get_batch(client, sample("I17-5004.pdf"))["files"][0]["paper_id"]
    with connect(tmp_path) as db:
        refs = db.execute("SELECT * FROM paper_references WHERE source_paper_id=? ORDER BY ordinal", (paper_id,)).fetchall()
        left, right = refs[3:5]
        db.execute("DELETE FROM paper_references WHERE id=?", (right["id"],))
        db.executemany("UPDATE paper_references SET ordinal=ordinal-1 WHERE id=?", [(ref["id"],) for ref in refs[5:]])
        locations = json.loads(left["locations_json"]) + json.loads(right["locations_json"])
        db.execute("UPDATE paper_references SET raw_citation=?,locations_json=? WHERE id=?",
                   (left["raw_citation"] + " " + right["raw_citation"], json.dumps(locations), left["id"]))
        index_reference(db, db.execute("SELECT * FROM paper_references WHERE id=?", (left["id"],)).fetchone())
        units = db.execute("SELECT * FROM source_units WHERE paper_id=? ORDER BY id", (paper_id,)).fetchall()

    scheduled = repair(tmp_path)
    new_ids = scheduled["reference_ids"]
    assert scheduled["changed"] and new_ids[0] == left["id"]
    assert repair(tmp_path) == {"paper_id": paper_id, "reference_ids": new_ids, "changed": False}
    queries = []

    def vendor(request):
        if request.url.host == "api.datacite.org":
            return default_vendor(request)
        queries.append(request.url.params["query.bibliographic"])
        return ok({"items": []})

    with TestClient(create_app(settings(tmp_path), crossref_transport=httpx.MockTransport(vendor))) as client:
        job = wait(client, f"{API}/jobs/{scheduled['doi_job_id']}?items=all", "status", {"queued", "running"})
        assert job["status"] == "succeeded" and job["progress"]["total"] == 2
        assert [item["reference_id"] for item in job["items"]] == new_ids
        report = lookup(client, paper_id)
        assert len(report["references"]) == 11
        assert [ref["id"] for ref in report["references"] if ref["id"] not in new_ids] == [r["id"] for r in refs if r["ordinal"] not in {4, 5}]
        assert queries == ["Convolutional Sequence to Sequence Learning Gehring 2017",
                           "On using monolingual corpora in neural machine translation Gülçehre 2015"]
    with connect(tmp_path) as db:
        assert db.execute("SELECT * FROM source_units WHERE paper_id=? ORDER BY id", (paper_id,)).fetchall() == units


def arxiv_record(identifier, title, year, authors):
    return {"attributes": {"doi": f"10.48550/arxiv.{identifier}", "url": f"https://arxiv.org/abs/{identifier}",
                           "publisher": "arXiv", "state": "findable", "types": {"resourceTypeGeneral": "Preprint"},
                           "titles": [{"title": title}], "publicationYear": year,
                           "creators": [{"name": name} for name in authors]}}


@pytest.mark.parametrize("mismatch", ["titles", "creators", "publicationYear"])
def test_datacite_checks_the_title_ordered_authors_and_year(mismatch):
    title = "Example preprint"
    creators = ["Gulcehre, Caglar", "Firat, Orhan"]
    row = arxiv_record("1503.03535", title, 2015, creators)
    ref = {"title_key": "example preprint", "authors": ["Çağlar Gülçehre", "and Orhan Firat"], "year": 2015}
    assert matched_doi(ref, row) == "10.48550/arxiv.1503.03535"
    row["attributes"][mismatch] = {"titles": [{"title": "Another title"}],
                                    "creators": [{"name": name} for name in reversed(creators)],
                                    "publicationYear": 2016}[mismatch]
    assert matched_doi(ref, row) is None


def test_existing_arxiv_references_backfill_datacite_only_after_crossref_misses(tmp_path):
    with TestClient(create_app(settings(tmp_path), crossref_transport=httpx.MockTransport(default_vendor))) as client:
        paper_id = get_batch(client, sample("I17-5004.pdf"))["files"][0]["paper_id"]
        before = lookup(client, paper_id)
    target = before["references"][3:5]
    assert all(ref["doi_state"] == "not_found" and ref["doi_url"] is None for ref in target)
    left = arxiv_record("1705.03122", target[0]["title"], 2017,
                        ["Gehring, Jonas", "Auli, Michael", "Grangier, David", "Yarats, Denis", "Dauphin, Yann N."])
    right = arxiv_record("1503.03535", target[1]["title"], 2015,
                         ["Gulcehre, Caglar", "Firat, Orhan", "Xu, Kelvin", "Cho, Kyunghyun", "Barrault, Loic", "Lin, Huei-Chi",
                          "Bougares, Fethi", "Schwenk, Holger", "Bengio, Yoshua"])
    scheduled = queue_doi_backfill(tmp_path)
    ids = [ref["id"] for ref in target]
    assert scheduled["changed"] and scheduled["reference_ids"] == ids
    assert queue_doi_backfill(tmp_path) == scheduled | {"changed": False}
    calls = []

    def vendor(request):
        assert request.method == "GET" and not request.content and "authorization" not in request.headers
        calls.append((request.url.host, request.url.path))
        if request.url.host == "api.crossref.org":
            return default_vendor(request)
        assert request.url.host == "api.datacite.org"
        if request.url.path == "/dois":
            assert request.url.params["query"] == 'titles.title:"convolutional sequence to sequence learning" AND publicationYear:2017'
            return httpx.Response(200, json={"data": [left], "meta": {"total": 1}})
        assert request.url.path == "/dois/10.48550/arxiv.1503.03535"
        return httpx.Response(200, json={"data": right})

    with TestClient(create_app(settings(tmp_path), crossref_transport=httpx.MockTransport(vendor))) as client:
        job = wait(client, f"{API}/jobs/{scheduled['doi_job_id']}?items=all", "status", {"queued", "running"})
        assert job["status"] == "succeeded" and [row["reference_id"] for row in job["items"]] == ids
        assert calls == [("api.crossref.org", "/works"), ("api.datacite.org", "/dois"),
                         ("api.crossref.org", "/works"), ("api.datacite.org", "/dois/10.48550/arxiv.1503.03535")]
        newer = lookup(client, paper_id)["references"]
        assert [ref for ref in newer if ref["id"] not in ids] == [ref for ref in before["references"] if ref["id"] not in ids]
        for ref, record in zip(newer[3:5], (left, right)):
            assert ref["doi_source"] == "datacite_arxiv" and ref["doi_state"] == "verified"
            assert ref["doi_url"] == "https://doi.org/" + record["attributes"]["doi"]
            assert ref["doi_url"] in fragment(client, paper_id, ref)


@pytest.mark.parametrize("target_first", [True, False])
def test_ac07_real_papers_in_both_orders(tmp_path, target_first):
    source, target = sample(LUONG), sample(JEAN)
    with TestClient(create_app(settings(tmp_path), crossref_transport=httpx.MockTransport(default_vendor))) as client:
        if target_first:
            target_id = get_batch(client, target)["files"][0]["paper_id"]
        source_id = get_batch(client, source)["files"][0]["paper_id"]
        before = entry(lookup(client, source_id), JEAN_TITLE)
        assert before["doi_url"] == "https://doi.org/" + JEAN_DOI
        assert before["raw_doi"] is None and before["doi_source"] == "crossref_bibliographic"
        assert before["locations"][0]["page"] == 10
        assert "Jean" in before["raw_citation"] and "Gregor" not in before["raw_citation"]
        if not target_first:
            assert before["target_paper_id"] is None
            target_id = get_batch(client, target)["files"][0]["paper_id"]
        after = entry(lookup(client, source_id), JEAN_TITLE)
        assert after["match_state"] == "matched" and after["match_basis"] == "bibliographic"
        assert after["target_paper_id"] == target_id
        assert lookup(client, target_id)["doi_state"] is None
        assert {k: after[k] for k in ("id", "raw_citation", "locations", "doi_checked_at", "verified_doi")} == {
            k: before[k] for k in ("id", "raw_citation", "locations", "doi_checked_at", "verified_doi")}
        html = fragment(client, source_id, after)
        assert f'href="/papers/{target_id}" class="citation-target"' in html
        assert f"/papers/{source_id}/pdf-view/10" in html
        assert JEAN_TITLE in client.get(f"/papers/{target_id}").text
        assert all(r["target_paper_id"] != source_id for r in lookup(client, target_id)["references"])


def test_ac06_ambiguity_and_outage_retry_only_failed(tmp_path):
    source = sample(LUONG)
    requests = []
    failing = True
    cho = "Learning phrase representations using RNN encoder-decoder for statistical machine translation"
    fraser = "Measuring word alignment quality for statistical machine translation"
    kalchbrenner = "Recurrent continuous translation models"

    def vendor(request):
        if request.url.host == "api.datacite.org":
            return default_vendor(request)
        assert request.method == "GET" and request.url.host == "api.crossref.org" and not request.content
        assert "authorization" not in request.headers
        assert set(request.url.params) == {"rows", "query.bibliographic"} and request.url.params["rows"] == "10"
        query = request.url.params["query.bibliographic"]
        requests.append(query)
        if query.startswith(cho):
            return ok({"items": [work("10.12345/cho-a", cho, "Cho", 2014), work("10.12345/cho-b", cho, "Cho", 2014)]})
        if query.startswith(fraser):
            if failing:
                return httpx.Response(503)
            return ok({"items": [work("10.1162/coli.2007.33.3.293", fraser, "Fraser", 2007)]})
        if query.startswith(kalchbrenner):
            if failing:
                raise httpx.ConnectTimeout("simulated", request=request)
            return ok({"items": []})
        return default_vendor(request)

    with TestClient(create_app(settings(tmp_path, attempts=2), crossref_transport=httpx.MockTransport(vendor))) as client:
        paper_id = get_batch(client, source)["files"][0]["paper_id"]
        before = lookup(client, paper_id)
        assert before["doi_job"]["status"] == "partial"
        a, b, c = (entry(before, title) for title in (cho, fraser, kalchbrenner))
        assert a["doi_state"] == "unconfirmed" and a["doi_url"] is None
        assert b["doi_error"]["code"] == "DOI_UNAVAILABLE" and b["doi_url"] is None
        assert c["doi_error"]["code"] == "DOI_TIMEOUT" and c["doi_url"] is None
        assert sum(q.startswith(fraser) for q in requests) == sum(q.startswith(kalchbrenner) for q in requests) == 2
        assert "DOI 无法确认" in fragment(client, paper_id, a)
        assert "DOI 核验失败" in fragment(client, paper_id, b)
        assert "重试失败的 DOI 核验" in client.get(f"/papers/{paper_id}").text
        assert "https://doi.org/" not in fragment(client, paper_id, a) + fragment(client, paper_id, b)
        assert a["raw_citation"] in fragment(client, paper_id, a)
        failing = False
        start = len(requests)
        url = before["doi_job"]["status_url"]
        headers = {"Idempotency-Key": "m4-failure"}
        response = client.post(url + "/retry", headers=headers, json={"mode": "failed"})
        assert response.status_code == 202
        job = wait(client, response.json()["status_url"], "status", {"queued", "running", "waiting_retry"})
        assert job["status"] == "succeeded" and job["progress"]["total"] == 2
        assert client.post(url + "/retry", headers=headers, json={"mode": "failed"}).json()["job_id"] == job["job_id"]
        assert len(requests[start:]) == 2 and all(q.startswith((fraser, kalchbrenner)) for q in requests[start:])
        after = lookup(client, paper_id)
        assert entry(after, cho) == a and entry(after, JEAN_TITLE) == entry(before, JEAN_TITLE)
        assert entry(after, fraser)["doi_state"] == "verified"
        assert entry(after, kalchbrenner)["doi_state"] == "not_found"
        assert entry(after, fraser)["raw_citation"] == b["raw_citation"] and entry(after, fraser)["locations"] == b["locations"]


def test_ac07_links_when_crossref_is_disabled(tmp_path):
    source, target = sample(LUONG), sample(JEAN)
    with TestClient(create_app(settings(tmp_path, enabled=False))) as client:
        source_id = get_batch(client, source)["files"][0]["paper_id"]
        target_id = get_batch(client, target)["files"][0]["paper_id"]
        match = entry(lookup(client, source_id), JEAN_TITLE)
        assert match["doi_state"] == "pending" and match["doi_url"] is None
        assert match["target_paper_id"] == target_id and match["match_basis"] == "bibliographic"


def test_ac13_direct_doi_real_plos_citation_and_conflicting_metadata(tmp_path):
    source = sample(PLOS)
    calls = []

    def vendor(request):
        calls.append(request.url)
        if request.url.path == "/works/10.1556/acr.1.2000.2.1":
            return ok(work("10.1556/acr.1.2000.2.1", "A conflicting paper", "Wrong", 2000))
        return default_vendor(request)

    with TestClient(create_app(settings(tmp_path), crossref_transport=httpx.MockTransport(vendor))) as client:
        paper = get_batch(client, source)["files"][0]["paper_id"]
        details = lookup(client, paper)
        citation = entry(details, LAVIOSA_TITLE)
        assert citation["raw_doi"] == LAVIOSA == citation["verified_doi"]
        assert citation["doi_source"] == "crossref_direct" and citation["target_paper_id"] is None
        assert LAVIOSA in citation["raw_citation"]
        assert f'href="https://doi.org/{LAVIOSA}"' in fragment(client, paper, citation)
        assert any(url.path == f"/works/{LAVIOSA}" and not url.query for url in calls)
        conflict = next(ref for ref in details["references"] if ref["raw_doi"] == "10.1556/acr.1.2000.2.1")
        assert conflict["doi_state"] == "unconfirmed" and conflict["doi_url"] is None
        assert 'href="https://doi.org/' not in fragment(client, paper, conflict)


def explicit_doi(source, folder, y):
    folder.mkdir(parents=True, exist_ok=True)
    result = folder / f"target-{y}.pdf"
    with pymupdf.open(source) as doc:
        doc[0].insert_text((72, y), "DOI: 10.3115/v1/P15-1001", fontsize=8)
        doc.save(result)
    return result


def test_same_doi_different_versions_preview_skip_reopen_and_keep(tmp_path):
    source, target = sample(LUONG), sample(JEAN)
    first = explicit_doi(target, tmp_path / "samples", 22)
    next_version = explicit_doi(target, tmp_path / "samples", 26)
    calls = []

    def vendor(request):
        calls.append(request.url.path)
        return default_vendor(request)

    with TestClient(create_app(settings(tmp_path / "library"), crossref_transport=httpx.MockTransport(vendor))) as client:
        primary = get_batch(client, first)["files"][0]["paper_id"]
        citing = get_batch(client, source)["files"][0]["paper_id"]
        assert entry(lookup(client, citing), JEAN_TITLE)["match_basis"] == "verified_doi"
        batch = get_batch(client, next_version)
        assert batch["state"] == "waiting_input"
        file = batch["files"][0]
        assert file["duplicate_paper_id"] == primary and file["paper_id"] != primary
        assert "只读预览" in client.get(f"/papers/{file['paper_id']}").text
        assert client.get(f"{API}/papers/{file['paper_id']}/pdf").status_code == 200
        assert client.get(API + "/papers").json()["total"] == 2
        assert calls.count("/works/" + JEAN_DOI) == 1
        url = f"{API}/import-files/{file['file_id']}/duplicate-decision"
        assert client.post(url, json={"decision": "skip"}).json()["state"] == "skipped"
        assert client.post(url, json={"decision": "skip"}).status_code == 202
        assert client.post(url, json={"decision": "keep_separate"}).status_code == 409
        assert client.get(f"/papers/{file['paper_id']}").status_code == 404
        reopened = get_batch(client, next_version)["files"][0]
        assert reopened["paper_id"] == file["paper_id"] and reopened["file_id"] != file["file_id"]
        assert reopened["state"] == "needs_decision"
        assert client.post(f"{API}/import-files/{reopened['file_id']}/duplicate-decision", json={"decision": "keep_separate"}).status_code == 202
        assert client.get(API + "/papers").json()["total"] == 3
        ambiguous = entry(lookup(client, citing), JEAN_TITLE)
        assert ambiguous["match_state"] == "ambiguous" and ambiguous["target_paper_id"] is None
        assert ambiguous["verified_doi"] == JEAN_DOI
        assert doi_key("https://doi.org/10.1002/(SICI)test).") == "10.1002/(sici)test"
