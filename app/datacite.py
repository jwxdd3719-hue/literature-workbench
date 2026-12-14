"""Verify arXiv preprint references using public DataCite metadata."""

import re
from urllib.parse import quote, urlsplit

from .citation_text import doi_key, key
from .crossref import CrossrefError, DoiClient, Result


ARXIV_ID = r"(?:\d{4}\.\d{4,5}|[a-z][a-z.\-]+/\d{7})"
ARXIV_DOI = re.compile(rf"10\.48550/arxiv\.({ARXIV_ID})", re.I)
ARXIV_CITATION = re.compile(r"\b(?:arxiv|corr)\b", re.I)
EXPLICIT_ID = re.compile(rf"(?:\barxiv\s*:\s*|\babs/)({ARXIV_ID})(?:v\d+)?(?![\w])", re.I)


def name_key(name):
    name = re.sub(r"^and\s+", "", name.strip(), flags=re.I)
    surname, comma, given = name.partition(",")
    return key(f"{given} {surname}" if comma else name)


def matched_doi(entry, row):
    item = row.get("attributes") if isinstance(row, dict) else None
    if not isinstance(item, dict) or not isinstance(item.get("doi"), str):
        return None
    doi = doi_key(item["doi"])
    match = ARXIV_DOI.fullmatch(doi or "")
    if not match or item.get("publisher") != "arXiv" or item.get("state") != "findable":
        return None
    types = item.get("types")
    if not isinstance(types, dict) or types.get("resourceTypeGeneral") != "Preprint":
        return None
    try:
        url = urlsplit(item["url"])
        title = item["titles"][0]["title"]
        authors = [name_key(creator["name"]) for creator in item["creators"]]
        year = item["publicationYear"]
    except (AttributeError, KeyError, IndexError, TypeError, ValueError):
        return None
    if (url.scheme == "https" and url.netloc == "arxiv.org" and url.path.casefold() == f"/abs/{match[1]}"
            and isinstance(title, str) and key(title) == entry["title_key"] and year == entry["year"]
            and authors and all(authors) and authors == [name_key(name) for name in entry["authors"]]):
        return doi
    return None


class DataCite(DoiClient):
    def __init__(self, settings, transport=None):
        super().__init__(settings, transport, "https://api.datacite.org/", "application/vnd.api+json", "DOI_DATACITE_")

    async def request(self, endpoint, **params):
        payload = await self.get_json(endpoint, params, lookup=endpoint.startswith("dois/"))
        if payload is not None and "data" not in payload:
            raise CrossrefError("DOI_DATACITE_BAD_RESPONSE")
        return payload

    async def verify(self, entry):
        printed = entry["raw_doi"]
        source = entry["raw_citation"]
        expected = doi_key(printed)
        if printed:
            if not ARXIV_DOI.fullmatch(expected or ""):
                return Result("not_found")
        elif ARXIV_CITATION.search(source):
            ids = {value.casefold() for value in EXPLICIT_ID.findall(source)}
            if len(ids) > 1:
                return Result("unconfirmed")
            if ids:
                expected = "10.48550/arxiv." + ids.pop()
        else:
            return Result("not_found")

        if expected:
            payload = await self.request("dois/" + quote(expected, safe="/"))
            if payload is None:
                return Result("not_found")
            if not isinstance(payload["data"], dict):
                raise CrossrefError("DOI_DATACITE_BAD_RESPONSE")
            if matched_doi(entry, payload["data"]) == expected:
                return Result("verified", expected, "datacite_arxiv")
            return Result("unconfirmed")

        query = f'titles.title:"{entry["title_key"]}" AND publicationYear:{entry["year"]}'
        payload = await self.request("dois", query=query, prefix="10.48550", **{"page[size]": 10})
        rows, meta = payload["data"], payload.get("meta")
        if not isinstance(rows, list) or not isinstance(meta, dict) or not isinstance(meta.get("total"), int):
            raise CrossrefError("DOI_DATACITE_BAD_RESPONSE")
        if meta["total"] > len(rows):
            return Result("unconfirmed")
        matches = {doi for row in rows if (doi := matched_doi(entry, row))}
        if len(matches) == 1:
            return Result("verified", matches.pop(), "datacite_arxiv")
        return Result("unconfirmed" if rows else "not_found")
