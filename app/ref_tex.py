"""Project a single published audit version onto an existing TeX plan."""

import json

from . import citation_text, ref_audit, ref_rules


def refresh(db, pid, plan):
    if not (version := ref_audit.latest(db, pid)):
        return None
    rows = json.loads(version["rows_json"])
    old = plan["references"]
    output, covered = [], set()
    excluded = {
        ref_rules.coord(loc)
        for change in json.loads(version["changes_json"])
        if change["kind"] == "margin" and change["choice"] in ("auto", "accept")
        for source in change["sources"]
        for loc in ref_rules.locations(source)
    }
    pending = {
        uid for c in json.loads(version["changes_json"]) if c["choice"] == "pending" for uid in c["members"]
    }
    for r in rows:
        if r["bibliography_source"] != "pdf":
            continue
        if not (places := ref_rules.locations(r)):
            continue
        keys = set(map(ref_rules.coord, places))
        links, issues = [], json.loads(r["issue_codes_json"])
        aliases = [x for x in r.get("aliases", [r]) if x["bibliography_source"] == "pdf"]
        numbers = list(dict.fromkeys(x["original_number"] for x in aliases if x["original_number"]))
        for i, ref in enumerate(old):
            if keys.intersection(map(ref_rules.coord, ref["locations"])):
                covered.add(i)
                links.extend(ref.get("source_links", []))
                if ref.get("original_number") and ref["original_number"] not in numbers:
                    issues.append("REFERENCE_SEQUENCE")
        if r["uid"] in pending:
            issues.append("REFERENCE_SEQUENCE")
        for alias in aliases:
            links.extend(p["href"] for p in citation_text.citation_parts(alias["raw_citation"]) if p.get("href"))
            if alias["verified_doi"]:
                links.append(citation_text.doi_url("verified", alias["verified_doi"]))
        parts = citation_text.citation_parts(r["raw_citation"])
        existing = {p.get("href") for p in parts}
        output.append(
            {
                "raw_citation": r["raw_citation"],
                "raw_doi": r["raw_doi"],
                "parts": parts,
                "locations": places,
                "original_number": r["original_number"],
                "numbers": numbers,
                "issues": sorted(set(issues)),
                "source_links": [u for u in dict.fromkeys(links) if u not in existing],
                "origins": [
                    {"id": x["id"], "number": x["original_number"], "locations": ref_rules.locations(x)}
                    for x in aliases
                ],
            }
        )
    # Do not silently drop a historical source entry with no matching coordinates.
    for index, ref in enumerate(old):
        if index not in covered and not (
            ref["locations"] and all(ref_rules.coord(l) in excluded for l in ref["locations"])
        ):
            output.insert(min(index, len(output)), ref | {"issues": ref["issues"] + ["REFERENCE_SEQUENCE"]})
    for i, ref in enumerate(output, 1):
        ref["ordinal"] = i
    plan["references"] = output
    plan["reference_version"] = version["id"]
    return version["id"]
