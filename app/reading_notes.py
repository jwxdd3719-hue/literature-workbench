import json
import re

from pydantic import Field, StrictInt, field_validator

from .contracts import ClosedModel
from .errors import invalid_if
from .db import dump, fetch_one, scalar

INTRO = re.compile(r"introduction|motivation|problem|background|general.system", re.I)
METHOD = re.compile(r"method|approach|model|theorem|definition|entropy|channel|system|framework", re.I)
RESULT = re.compile(r"result|experiment|evaluation|conclu|analysis|performance|capacity|discussion", re.I)
SENTENCE = re.compile(r"\s+")
HAN = re.compile(r"[\u3400-\u9fff]")
COMPONENTS = ("question", "method", "results", "contribution")
ROLE_CUES = {
    "question": (INTRO, re.compile(
        r"\b(?:fundamental problem|we investigate|problem of|the goal is|little work|remains unclear|the purpose)\b", re.I,
    )),
    "method": (METHOD, re.compile(r"\b(?:we use|we apply|we design|we propose|we derive|consists of)\b", re.I)),
    "results": (RESULT, re.compile(
        r"\b(?:gain of|results show|we show|theorem|BLEU points|outperform|improvement of|achieve[ds]?|is not in general possible)\b",
        re.I,
    )),
    "contribution": (INTRO, re.compile(r"\b(?:we propose|we introduce|we design|novel|we will extend|our contribution)\b", re.I)),
}
SENTENCE_BOUNDARY = re.compile(r"(?<=[.!?])\s+(?=[A-Z])")


class EvidenceOutput(ClosedModel):
    unit_id: StrictInt | None = None
    quote: str | None = Field(default=None, max_length=350)
    section_id: StrictInt | None = None


class NoteOutput(ClosedModel):
    text_zh: str | None = Field(max_length=1800)
    evidence: list[EvidenceOutput] = Field(max_length=3)

    @field_validator("text_zh")
    @classmethod
    def chinese_or_missing(cls, value):
        text = (value or "").strip()
        return text if HAN.search(text) and text.rstrip("：:。") not in {
            "研究问题", "研究方法", "主要结果", "结果", "贡献", "作者主张的贡献", "暂无", "待核对",
        } else None


class SummaryTranslation(ClosedModel):
    text_zh: str = Field(min_length=1, max_length=10000)

    @field_validator("text_zh")
    @classmethod
    def chinese_text(cls, value):
        text = value.strip()
        invalid_if(not HAN.search(text), "Chinese text expected")
        return text


def selected_excerpts(db, paper_id):
    rows = list(db.execute(
        """SELECT u.id,u.section_id,u.kind,u.original_text,u.parse_state,u.locations_json,s.title AS section_title
           FROM source_units u LEFT JOIN sections s ON u.section_id=s.id
           WHERE u.paper_id=? AND u.pdf_role IS NULL AND length(u.original_text)>=45
           ORDER BY CASE u.kind WHEN 'abstract' THEN 0 ELSE 1 END,u.ordinal""", (paper_id,)))
    abstract = [row for row in rows if row["kind"] == "abstract"]
    body = [row for row in rows if row["kind"] == "body"
            and len(row["original_text"].split()) >= 10 and "\n" not in row["original_text"]]
    reliable = [row for row in body if row["parse_state"] == "ready"] or body
    choices = {row["id"]: row for row in abstract}

    def add(candidates, limit, one_per_section=False):
        sections = set()
        count = 0
        for row in candidates:
            if row["id"] in choices or one_per_section and row["section_id"] in sections:
                continue
            choices[row["id"]] = row
            sections.add(row["section_id"])
            count += 1
            if count >= limit:
                break

    add((row for row in reliable if INTRO.search(row["section_title"] or "")), 2)
    add(reliable, 2 if not abstract else 1, True)
    add((row for row in reliable if RESULT.search(row["section_title"] or "")), 3, True)
    add((row for row in reliable if METHOD.search(row["section_title"] or "")), 3, True)
    if reliable:
        middle = len(reliable) // 2
        add((reliable[i] for i in (middle, len(reliable) // 4, min(len(reliable) - 1, middle * 3 // 2))), 2)
    add(reversed(reliable), 1, True)
    selections = {}
    for row in rows:
        if row["id"] not in choices:
            continue
        cap = 4000 if row["kind"] == "abstract" else 610
        text = row["original_text"]
        if len(text) > cap:
            head = text[:cap]
            complete_char = max(head.rfind(". "), head.rfind("? "), head.rfind("! "))
            text = head[:complete_char + 1] if complete_char > len(head) // 2 else head.rsplit(" ", 1)[0]
        selections[row["id"]] = (row, text)
    return selections


def evidence_payload(selections):
    return [
        {"unit_id": unit["id"], "section_id": unit["section_id"], "section": unit["section_title"],
         "type": unit["kind"], "text": text}
        for unit, text, _ in selections.values()
    ]


def component_excerpts(selections, component):
    section_pattern, claim_pattern = ROLE_CUES[component]

    def priority(piece):
        row, text, _ = piece
        return (
            bool(claim_pattern.search(text)),
            2 * (row["kind"] == "abstract") + bool(section_pattern.search(row["section_title"] or "")),
            row["parse_state"] == "ready",
        )

    pieces, focused = {}, {}
    for unit_id, (row, text) in selections.items():
        pieces[unit_id] = (row, text, 0)
        if not (matches := list(claim_pattern.finditer(text))):
            continue
        boundaries = [0, *(match.end() for match in SENTENCE_BOUNDARY.finditer(text)), len(text)]
        first, last = matches[0].start(), matches[-1].end()
        start = max(boundary for boundary in boundaries if boundary <= first)
        end = min(boundary for boundary in boundaries if boundary >= last)
        focused[unit_id] = (row, text[start:end].rstrip(), start)
    ranked = sorted((focused or pieces).items(), key=lambda item: priority(item[1]), reverse=True)
    # Include the abstract conclusion even when the strongest cue occurs in the introduction.
    selected = {key: piece for key, piece in pieces.items() if piece[0]["kind"] == "abstract"}
    for key, piece in ranked:
        if len(selected) >= 4:
            break
        selected.setdefault(key, piece)
    return selected


def locate_evidence(db, paper_id, item, selections):
    section_ids = {row["section_id"] for row, _, _ in selections.values() if row["section_id"] is not None}
    if item.unit_id is None:
        if item.section_id not in section_ids or item.quote:
            return None, False
        section = fetch_one(db, "SELECT page_from,page_to FROM sections WHERE id=? AND paper_id=?",
                             (item.section_id, paper_id))
        if not section:
            return None, False
        return {
            "unit_id": None, "section_id": item.section_id, "char_from": None, "char_to": None, "quote": None,
            "page_from": section["page_from"], "page_to": section["page_to"], "locations": [],
        }, False

    if item.unit_id not in selections or not item.quote:
        return None, False
    unit, excerpt, excerpt_start = selections[item.unit_id]
    if item.section_id is not None and item.section_id != unit["section_id"]:
        return None, False
    words = SENTENCE.split(item.quote.strip())
    if len(words) < 2 or len(item.quote.strip()) < 8:
        return None, False
    matches = list(re.finditer(r"\s+".join(map(re.escape, words)), excerpt, re.I))
    if len(matches) != 1:
        return None, False
    start, end = (index + excerpt_start for index in matches[0].span())
    locations = [loc for loc in json.loads(unit["locations_json"])
                 if "char_from" in loc and loc["char_from"] < end and loc["char_to"] > start]
    pages = [loc["page"] for loc in locations]
    return {
        "unit_id": item.unit_id, "section_id": unit["section_id"], "char_from": start, "char_to": end,
        "quote": unit["original_text"][start:end], "page_from": min(pages) if pages else None,
        "page_to": max(pages) if pages else None, "locations": locations,
    }, bool(pages) and unit["parse_state"] == "ready"


def save_notes(db, paper_id, model_name, outputs, selections):
    note_id = scalar(db,
        """INSERT INTO reading_notes(paper_id,model_name) VALUES(?,?)
           ON CONFLICT(paper_id) DO UPDATE SET model_name=excluded.model_name,
           updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') RETURNING id""", (paper_id, model_name))
    db.executemany("DELETE FROM note_items WHERE note_id=? AND component=?",
                   [(note_id, component) for component in outputs])
    seen = set()
    for component, item in outputs.items():
        evidence = {}
        supported = False
        if item.text_zh:
            for candidate in item.evidence:
                match, reliable = locate_evidence(db, paper_id, candidate, selections[component])
                if match:
                    evidence[(match["unit_id"], match["section_id"], match["char_from"])] = match
                supported |= reliable
        claim = re.sub(r"\W+", "", item.text_zh) if item.text_zh else ""
        if claim and claim in seen:
            issue = "REPEATED_CLAIM"
            evidence.clear()
        else:
            issue = None if supported else "SOURCE_NEEDS_REVIEW" if evidence else "INSUFFICIENT_EVIDENCE"
        if claim:
            seen.add(claim)
        item_id = db.execute(
            "INSERT INTO note_items(note_id,component,text_zh,state,issue_code) VALUES(?,?,?,?,?)",
            (note_id, component, item.text_zh, "ready", issue)).lastrowid
        db.executemany(
            """INSERT INTO note_evidence(item_id,ordinal,unit_id,section_id,char_from,char_to,quote,page_from,
               page_to,locations_json) VALUES(?,?,?,?,?,?,?,?,?,?)""",
            [(item_id, ordinal, row["unit_id"], row["section_id"], row["char_from"], row["char_to"], row["quote"],
              row["page_from"], row["page_to"], dump(row["locations"]))
             for ordinal, row in enumerate(evidence.values(), 1)])
