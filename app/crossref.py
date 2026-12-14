"""Crossref transport and conservative, local verification of its candidates."""

import asyncio
import re
import time
from dataclasses import dataclass
from difflib import SequenceMatcher
from urllib.parse import quote

import httpx

from .citation_text import doi_key, family, key, venue_key
from .model_client import retry_delay

ERRORS = {
    "DOI_TIMEOUT": "Crossref 请求超时，可重试。",
    "DOI_UNAVAILABLE": "Crossref 暂时不可用，可重试。",
    "DOI_RATE_LIMITED": "Crossref 请求受限，可稍后重试。",
    "DOI_BAD_RESPONSE": "Crossref 返回的数据无法使用，可重试。",
    "DOI_DATACITE_TIMEOUT": "DataCite 请求超时，可重试。",
    "DOI_DATACITE_UNAVAILABLE": "DataCite 暂时不可用，可重试。",
    "DOI_DATACITE_RATE_LIMITED": "DataCite 请求受限，可稍后重试。",
    "DOI_DATACITE_BAD_RESPONSE": "DataCite 返回的数据无法使用，可重试。",
    "DOI_INTERRUPTED": "DOI 核验已中断，可恢复。",
}


def error_data(code):
    return {"code": code, "message": ERRORS[code], "retryable": True} if code in ERRORS else None


class CrossrefError(Exception):
    def __init__(self, code, automatic=False, retry_after=0):
        self.code, self.automatic, self.retry_after = code, automatic, retry_after


@dataclass(frozen=True)
class Result:
    state: str
    doi: str | None = None
    source: str | None = None
    metadata: dict | None = None


def metadata(work):
    if not isinstance(work, dict) or not isinstance(work.get("DOI"), str):
        return None
    if not (doi := doi_key(work["DOI"])):
        return None
    titles = work.get("title")
    title = titles[0] if isinstance(titles, list) and titles and isinstance(titles[0], str) else ""
    authors = work.get("author")
    first = authors[0] if isinstance(authors, list) and authors and isinstance(authors[0], dict) else {}
    surname = first.get("family")
    years = set()
    for field in ("issued", "published", "published-print", "published-online"):
        try:
            year = work[field]["date-parts"][0][0]
            if isinstance(year, int) and 1000 <= year <= 3000:
                years.add(year)
        except (KeyError, IndexError, TypeError):
            pass
    venues = work.get("container-title")
    venue = venues[0] if isinstance(venues, list) and venues and isinstance(venues[0], str) else ""
    return {"doi": doi, "title_key": key(title), "first_author_key": key(surname) if isinstance(surname, str) else "",
            "years": sorted(years), "venue_key": venue_key(venue)}


def publication_conflict(entry, candidate):
    actual = venue_key(entry.get("venue"))
    return actual and candidate["venue_key"] and actual != candidate["venue_key"]


def exact(entry, candidate):
    return (entry["title_key"] and entry["first_author_key"] and entry["year"]
            and entry["title_key"] == candidate["title_key"]
            and entry["first_author_key"] == candidate["first_author_key"]
            and entry["year"] in candidate["years"] and not publication_conflict(entry, candidate))


def plausible(entry, candidate):
    if not candidate["title_key"] or publication_conflict(entry, candidate):
        return False
    same_title = entry["title_key"] == candidate["title_key"]
    same_author = entry["first_author_key"] == candidate["first_author_key"]
    close_title = SequenceMatcher(None, entry["title_key"], candidate["title_key"], autojunk=False).ratio() >= .91
    return same_title or (same_author and close_title)


class DoiClient:
    """Shared HTTP policy. Only Crossref uses the provider's pacing headers."""
    def __init__(self, settings, transport, url, accept, prefix, agent="LiteratureWorkbench/1.0"):
        self.settings, self.prefix = settings, prefix
        self.timeout = settings.doi_read_timeout + settings.doi_connect_timeout
        self.client = httpx.AsyncClient(
            base_url=url, headers={"User-Agent": agent, "Accept": accept}, transport=transport,
            timeout=httpx.Timeout(settings.doi_read_timeout, connect=settings.doi_connect_timeout),
            follow_redirects=False, trust_env=False,
        )

    async def get_json(self, endpoint, params, *, lookup, on_headers=None):
        try:
            async with asyncio.timeout(self.timeout):
                response = await self.client.get(endpoint, params=params)
        except (TimeoutError, httpx.TimeoutException):
            raise CrossrefError(self.prefix + "TIMEOUT", True) from None
        except httpx.TransportError:
            raise CrossrefError(self.prefix + "UNAVAILABLE", True) from None
        status = response.status_code
        limited = status == 429
        wait = retry_delay(response.headers.get("Retry-After")) if limited or status >= 500 else 0
        if on_headers:
            on_headers(response, limited, wait)
        if status == 404 and lookup:
            return None
        if limited or status >= 500:
            raise CrossrefError(self.prefix + ("RATE_LIMITED" if limited else "UNAVAILABLE"), True, wait)
        if not response.is_success:
            raise CrossrefError(self.prefix + "UNAVAILABLE")
        try:
            payload = response.json()
            if isinstance(payload, dict):
                return payload
        except ValueError:
            pass
        raise CrossrefError(self.prefix + "BAD_RESPONSE")


class Crossref(DoiClient):
    def __init__(self, settings, transport=None):
        self.interval = settings.doi_interval
        self.next_request = 0.0
        self.schedule = asyncio.Lock()
        mailto = settings.crossref_mailto if re.fullmatch(r"[\w.+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]+", settings.crossref_mailto) else ""
        self.params = {"mailto": mailto} if mailto else {}
        agent = "LiteratureWorkbench/1.0" + (f" (mailto:{mailto})" if mailto else "")
        super().__init__(settings, transport, "https://api.crossref.org/", "application/json", "DOI_", agent)

    def update_schedule(self, response, limited, wait):
        try:
            rate = int(response.headers.get("X-Rate-Limit-Limit", 0))
            duration = re.fullmatch(r"(\d+(?:\.\d+)?)s", response.headers.get("X-Rate-Limit-Interval", ""))
            if rate > 0 and duration:
                self.next_request = max(self.next_request, time.monotonic() + float(duration[1]) / rate)
        except ValueError:
            pass
        if limited or wait:
            self.next_request = max(self.next_request, time.monotonic() + max(wait, 1 if limited else 0))

    async def request(self, endpoint, **params):
        async with self.schedule:
            await asyncio.sleep(max(0, self.next_request - time.monotonic()))
            self.next_request = time.monotonic() + self.interval
        payload = await self.get_json(endpoint, self.params | params, lookup=endpoint != "works",
                                      on_headers=self.update_schedule)
        if payload is None:
            return None
        if not isinstance(payload.get("message"), dict):
            raise CrossrefError("DOI_BAD_RESPONSE")
        return payload["message"]

    async def verify(self, entry):
        if (doi := doi_key(entry["raw_doi"])):
            data = await self.request("works/" + quote(doi, safe="/"))
            if data is None:
                return Result("not_found")
            if not (candidate := metadata(data)):
                raise CrossrefError("DOI_BAD_RESPONSE")
            if candidate["doi"] == doi and exact(entry, candidate):
                return Result("verified", doi, "crossref_direct", candidate)
            return Result("unconfirmed")
        if entry["raw_doi"] or not all(entry[f] for f in ("title_key", "first_author_key", "year")):
            return Result("unconfirmed")
        first = family(entry["authors"][0]) if entry["authors"] else entry["first_author_key"]
        data = await self.request("works", **{"query.bibliographic": f"{entry['title']} {first} {entry['year']}", "rows": 10})
        if not isinstance(data.get("items"), list):
            raise CrossrefError("DOI_BAD_RESPONSE")
        valid = [candidate for item in data["items"][:10] if (candidate := metadata(item))]
        if data["items"] and not valid:
            raise CrossrefError("DOI_BAD_RESPONSE")
        matches = {candidate["doi"]: candidate for candidate in valid if exact(entry, candidate)}
        related = {candidate["doi"] for candidate in valid if plausible(entry, candidate)}
        if len(matches) == 1 and related == matches.keys():
            doi, candidate = next(iter(matches.items()))
            return Result("verified", doi, "crossref_bibliographic", candidate)
        return Result("unconfirmed" if related else "not_found")
