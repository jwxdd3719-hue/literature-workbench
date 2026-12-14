"""Recover abstracts from the original PDF text blocks, including journal sidebars."""
import json
import re
import unicodedata

HEADER = re.compile(r"^(?:a\s*b\s*s\s*t\s*r\s*a\s*c\s*t\b|摘\s*要|summary\b)\s*[:：.．—–-]?\s*", re.I)
STOP = re.compile(r"^(?:(?:author\s+)?key\s*words?\b|index terms\b|关键词|关键字|(?:1|I)?\s*[.、]?\s*(?:introduction\b|background$|引言|绪论)|©|https?://|received\b|corresponding author\b|JEL\b)", re.I)


def extract(blocks):
    for page in range(1, 4):
        ordered = sorted((b for b in blocks if b["page_no"] == page), key=lambda b: (b["bbox"][1], b["bbox"][0]))
        for i, block in enumerate(ordered):
            lines = normalized(block)
            start = next((k for k, line in enumerate(lines) if HEADER.match(line)), None)
            if start is None:
                continue
            x, _, right, bottom = block["bbox"]
            lines = lines[start:]
            lines[0] = HEADER.sub("", lines[0], count=1)
            boxes = [block["bbox"]] if any(lines) else []
            for following in ordered[i+1:]:
                left, top, edge, end = following["bbox"]
                if edge < x - 8 or left > right + 8 or (x > 160 and left < x - 80 and right-x > 150):
                    continue
                if top - bottom > 45:
                    break
                more = normalized(following)
                if more and STOP.match(more[0]):
                    break
                boxes.append(following["bbox"])
                lines.extend(more)
                bottom = end
            parts = []
            for line in lines:
                if STOP.match(line):
                    break
                parts.append(line)
            text = re.split(r"\s+(?:key\s*words?|index terms|关键词)\s*[:：—–]|\s+©", " ".join(parts), flags=re.I)[0].strip()
            text = re.sub(r"\u00ad\s*", "", text)
            text = re.sub(r"(?<=[a-z])-\s+(?=[a-z])", "", text)
            if 40 <= len(text) <= 12000:
                return dict(kind="abstract", original_text=text, page_from=page, page_to=page,
                            locations=[dict(page=page, bbox=box, char_from=0, char_to=len(text)) for box in boxes], issues=[], protected_spans=[])


def normalized(block):
    return [unicodedata.normalize("NFKC", line).strip() for line in block["raw_text"].splitlines() if line.strip()]


def recover(db, pid):
    if db.execute("SELECT 1 FROM source_units WHERE paper_id=? AND kind='abstract'", (pid,)).fetchone():
        return True
    rows = db.execute("SELECT page_no,raw_text,bbox_json FROM pdf_blocks WHERE paper_id=? AND page_no<=3", (pid,))
    blocks = [dict(row, bbox=json.loads(row["bbox_json"])) for row in rows]
    unit = extract(blocks)
    if not unit:
        return False
    db.execute("""INSERT INTO source_units(paper_id,kind,ordinal,original_text,page_from,page_to,
                  parse_state,issue_codes_json,locations_json,protected_spans_json)
                  VALUES(?,'abstract',0,?,?,?,'ready','[]',?,'[]')""",
               (pid, unit["original_text"], unit["page_from"], unit["page_to"], json.dumps(unit["locations"])))
    paper = db.execute("SELECT authors_json,author_keywords_json FROM papers WHERE id=?", (pid,)).fetchone()
    authors = journal_byline(blocks, json.loads(paper["authors_json"]))
    if year := journal_year(blocks):
        db.execute("""UPDATE papers SET year=?,field_states_json=json_set(field_states_json,'$.year','present')
                      WHERE id=? AND year IS NULL""", (year, pid))
    keywords = json.loads(paper["author_keywords_json"]) or sidebar_keywords(blocks)
    db.execute("""UPDATE papers SET field_states_json=json_set(field_states_json,'$.abstract','present',
                '$.author_keywords',?),authors_json=?,author_keywords_json=? WHERE id=?""",
               ("present" if keywords else "missing", json.dumps(authors), json.dumps(keywords), pid))
    return True


def sidebar_keywords(blocks):
    for block in blocks:
        if block["page_no"] > 3:
            continue
        lines = normalized(block)
        if 2 <= len(lines) <= 16 and re.fullmatch(r"(?:author )?key ?words?[:：]?", lines[0], re.I):
            if all(len(line) <= 100 and not STOP.match(line) for line in lines[1:]):
                return [word.strip() for line in lines[1:] for word in re.split("[;,；]", line) if word.strip()]
    return []


def journal_byline(blocks, authors):
    """Recognize publisher bylines where each name ends with an affiliation letter."""
    if len(authors) > 1:
        return authors
    for block in blocks[:12]:
        text = block["raw_text"].strip()
        if block["page_no"] != 1 or not 2 <= text.count(",") <= 40 or len(text) > 1000:
            continue
        parts = re.split(r"\s*,\s*(?:[*†‡]\s*,\s*)?", text)
        matches = [re.fullmatch(r"([^\d,;\n]{2,70}\s[^\d,;\n]+?)\s+[a-z][*†‡]?", part) for part in parts]
        if all(matches):
            return [m[1].strip() for m in matches]
    return authors


def journal_year(blocks):
    """Prefer the volume imprint; submission dates can be a year earlier."""
    for block in blocks:
        if block["page_no"] != 1:
            continue
        match = re.fullmatch(r"[^\n]{3,130}\s+\d{1,4}\s+\(((?:19|20)\d{2})\)\s+\d{1,9}(?:[–-]\d+)?",
                             block["raw_text"].strip())
        if match:
            return int(match[1])
