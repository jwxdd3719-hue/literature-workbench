"""Retrieve publisher-deposited references and reconcile them with the original PDF bibliography."""

from urllib.parse import quote, urlencode

from . import citation_text, citations, crossref
from .db import dump, fetch_one, fetch_dicts

SCHOLAR = "https://scholar.google.com/scholar?"


def scholar_url(title, authors, year=None):
    title = (title or "").strip().replace('"', "")
    first = citation_text.family(authors[0]) if authors else ""
    query = " ".join(word for word in (f'"{title}"' if title else "", first, str(year) if year else "") if word)
    return SCHOLAR + urlencode({"q": query}) if title else None


def reference_search_url(reference):
    if (exact := scholar_url(reference["title"], reference["authors"], reference["year"])):
        return exact
    raw = " ".join(reference["raw_citation"].split())[:200]
    return SCHOLAR + urlencode({"q": raw}) if raw else None


def register_entry(record):
    if not isinstance(record, dict):
        return None
    raw = str(record.get("unstructured") or "").strip()[:4000]
    parsed_title, parsed_authors, parsed_year, parsed_venue, _, _ = citation_text.parse_citation(raw)
    title = str(record.get("article-title") or record.get("volume-title") or parsed_title or "").strip()[:400]
    author = str(record.get("author") or "").strip()[:250]
    authors = [author] if author else parsed_authors
    venue = str(record.get("journal-title") or parsed_venue or "").strip()[:300]
    year_value = str(record.get("year") or parsed_year)
    year = int(year_value) if year_value.isdecimal() and len(year_value) == 4 else None
    doi = citation_text.doi_key(str(record.get("DOI") or "")) or citation_text.doi_in_text(raw)
    if not (raw or title or doi):
        return None
    raw = raw or ". ".join(v for v in (author, str(year) if year else "", title, venue, doi) if v)
    return {"raw_citation": raw, "title": title or None, "authors_json": dump(authors), "year": year,
            "venue": venue or None, "title_key": citation_text.key(title) or None,
            "first_author_key": (citation_text.key(citation_text.family(authors[0]) or authors[0]) or None) if authors else None,
            "online_doi": doi}


def matches(reference, candidate):
    doi = candidate["online_doi"]
    known = {citation_text.doi_key(reference["raw_doi"]), reference["verified_doi"], reference["online_doi"]} - {None}
    if doi and known:
        return doi in known
    identity = ("title_key", "first_author_key", "year")
    raw = citation_text.key(candidate["raw_citation"])
    return (all(candidate[field] and reference[field] == candidate[field] for field in identity)
            or bool(raw and citation_text.key(reference["raw_citation"]) == raw))


def reconcile(db, paper_id, records):
    existing = fetch_dicts(db, "SELECT * FROM paper_references WHERE source_paper_id=? ORDER BY ordinal", (paper_id,))
    ordinal = max((row["ordinal"] for row in existing), default=0)
    for record in records:
        if not (entry := register_entry(record)):
            continue
        hits = [row for row in existing if matches(row, entry)]
        if len(hits) == 1:
            row = hits[0]
            doi = entry["online_doi"]
            if row["doi_state"] == "verified" or not doi or row["online_doi"] == doi:
                continue
            updated = fetch_one(db,
                """UPDATE paper_references SET online_doi=?,doi_state='pending',doi_error_code=NULL
                   WHERE id=? RETURNING *""", (doi, row["id"]))
            row.update(dict(updated))
        elif not hits:
            ordinal += 1
            row = fetch_one(db,
                """INSERT INTO paper_references(source_paper_id,ordinal,raw_citation,locations_json,parse_state,
                       issue_codes_json,bibliography_source,title,authors_json,year,venue,title_key,first_author_key,online_doi)
                   VALUES (:paper_id,:ordinal,:raw_citation,'[]','ready','[]','crossref',:title,:authors_json,:year,:venue,
                           :title_key,:first_author_key,:online_doi) RETURNING *""",
                entry | {"paper_id": paper_id, "ordinal": ordinal})
            existing.append(dict(row))
            citations.update_link(db, row)


async def online_records(verifier, paper):
    if paper["doi_state"] != "verified" or not paper["verified_doi"]:
        return []
    raw = await verifier.client.request("works/" + quote(paper["verified_doi"], safe="/"))
    if raw is None:
        return []
    record = crossref.metadata(raw)
    if not record or record["doi"] != paper["verified_doi"]:
        raise crossref.CrossrefError("DOI_BAD_RESPONSE")
    refs = raw.get("reference", [])
    if not isinstance(refs, list):
        raise crossref.CrossrefError("DOI_BAD_RESPONSE")
    return refs
