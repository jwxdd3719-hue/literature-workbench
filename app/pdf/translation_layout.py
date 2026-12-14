"""Identify source content and map it to stable translation units."""

import json
import re
from collections import defaultdict
from difflib import SequenceMatcher
from statistics import median

import pymupdf as pdf

from ..body_text import MATH_FONT, mask
from .document import KEYWORDS, PARSER_VERSION, SUBJECT_CLASS, journal_opening, parse, prepare_opening
from .layout import (
    MATH, PANEL_LABELS, TRANSLIGATURE, Line, blocks_by_role, column_for, column_split, display_operator_groups, make_unit, math_only, union,
    vertical_margin,
)
from .protected_geometry import compact_tables, contains_line, join_fraction_lines, vector_rules

TABLE = re.compile(r"^Table\s+(\d+)\s*[:.]", re.I)
TABLE_LABEL = re.compile(r"\b(?:avg\.?|average|model|dataset|docs|vocabulary|topics|results|accuracy|method|time|total|score|precision|recall)\b", re.I)
URL_TEXT = re.compile(r"^\d*\s*(?:https?\s*:|www\.)", re.I)


def normalized(text):
    return re.sub(r"[^\w]", "", text.casefold())


def contains(box, line):
    x = (line.bbox[0] + line.bbox[2]) / 2
    return box[0] - 1 <= x <= box[2] + 1 and box[1] - 1 <= line.baseline <= box[3] + 1


def table_regions(page, captions):
    # Booktabs-style tables often have disconnected horizontal rules and no outer border.
    rects = []
    rules = [d["rect"] for d in page.get_drawings() if d["rect"].height < 2 and d["rect"].width > 45]
    for lines in captions:
        if not (tag := TABLE.match(lines[0].text)):
            continue
        cap = pdf.Rect(union([line.bbox for line in lines]))
        x = (cap.x0 + cap.x1) / 2
        previous_caption = max((other[-1].bbox[3] for other in captions if other is not lines and
                                other[0].x - 15 < x < max(line.right for line in other) + 15
                                and other[-1].bbox[3] < cap.y0), default=0)
        above = [r for r in rules if r.x0 <= x <= r.x1 and previous_caption <= r.y1 <= cap.y0]
        below = [r for r in rules if r.x0 <= x <= r.x1 and 0 <= r.y0 - cap.y1 < 440]
        for upward, candidates in ((True, above), (False, below)):
            if not candidates: continue
            near = max(candidates, key=lambda r: r.y1) if upward else min(candidates, key=lambda r: r.y0)
            if (cap.y0 - near.y1 >= 30 if upward else near.y0 - cap.y1 >= 24): continue
            aligned = [r for r in candidates if abs(r.x0 - near.x0) < 7 and abs(r.x1 - near.x1) < 7]
            far, box = near, None
            for rule in sorted(aligned, key=lambda r: r.y0, reverse=upward)[1:]:
                gap = far.y0 - rule.y1 if upward else rule.y0 - far.y1
                if gap > 110: break
                far = rule
                top, bottom = (far, near) if upward else (near, far)
                box = (near.x0, top.y0, near.x1, bottom.y1)
            if box is not None:
                rects.append((tag[1], box, lines))
                break
    return rects


def source_lines(db, paper_id, doc):
    pages = [[] for _ in doc]
    for block in db.execute("SELECT * FROM pdf_blocks WHERE paper_id=? ORDER BY page_no,block_no", (paper_id,)):
        page = doc[block["page_no"] - 1]
        for spans in json.loads(block["spans_json"]):
            line = Line(block["page_no"], block["block_no"], union([span["bbox"] for span in spans]),
                        spans, page.cropbox.width, page.cropbox.height)
            if line.text:
                line.role = block["role"]
                pages[page.number].append(line)
    return pages


def author_metadata_and_folios(pages):
    for lines in pages:
        for block in blocks_by_role(lines):
            if any(KEYWORDS.match(line.text) for line in block):
                for line in block:
                    line.role = "keywords"
            elif any(SUBJECT_CLASS.match(line.text) for line in block):
                for line in block:
                    line.role = "front"
            elif len(block) == 1:
                line = block[0]
                if (line.text.isdecimal() and line.y > line.height * .80
                        and abs((line.x + line.right - line.width) / 2) < line.width * .035):
                    line.role = "folio"


def matching(lines, places):
    found = {}
    for place in places:
        if "bbox" not in place: continue
        for line in lines[place["page"] - 1]:
            if contains(place["bbox"], line):
                found[id(line)] = line
    return list(found.values())


def unit_identity(kind, text, locations):
    return kind, text, tuple((loc["page"], tuple(round(n, 2) for n in loc.get("bbox", ()))) for loc in locations)


def translation_rows(db, paper, source, lines, sections):
    stored = db.execute(
        "SELECT * FROM source_units WHERE paper_id=? AND pdf_role IS NULL ORDER BY kind,ordinal", (paper["id"],),
    ).fetchall()
    rows = [(row, matching(lines, json.loads(row["locations_json"])), None) for row in stored]
    has_abstract = any(row["kind"] == "abstract" for row in stored)
    opening_missing = not has_abstract and journal_opening(lines)
    if not (opening_missing or any(vertical_margin(line) for _, matched, _ in rows for line in matched)):
        return rows, set()
    # Older imports can contain a running margin in the middle of a paragraph. Use the corrected
    # source units for this rendition, and reuse a saved unit only when its text and source agree.
    fresh = parse(source)
    identities = {unit_identity(row["kind"], row["original_text"], json.loads(row["locations_json"])): row
                  for row in stored}
    if has_abstract:
        originals = [(row, matched, None) for row, matched, _ in rows if row["kind"] == "abstract"]
    else:
        originals = []
    old_sections = {(row["page_from"], normalized(row["title"])): row["id"] for row in sections}
    fresh_sections = {row["ordinal"]: old_sections.get((row["page_from"], normalized(row["title"])))
                      for row in fresh["sections"]}
    used_ids = {row["id"] for row, _, _ in originals}
    for unit in fresh["units"]:
        if unit["kind"] == "abstract" and has_abstract:
            continue
        matches = matching(lines, unit["locations"])
        if (known := identities.get(unit_identity(unit["kind"], unit["original_text"], unit["locations"]))):
            used_ids.add(known["id"])
            originals.append((known, matches, None))
            continue
        section_id = fresh_sections.get(unit.get("section"))
        if unit["kind"] == "body" and section_id is None:
            section_id = next((row["id"] for row in reversed(sections) if row["page_from"] <= unit["page_from"]),
                              sections[0]["id"] if sections else None)
        if unit["kind"] == "body" and section_id is None:
            continue
        replacement = unit | {"section_id": section_id, "pdf_role": "recovered" if unit["kind"] == "body" else None}
        pending_row = {
            "id": None, "kind": unit["kind"], "original_text": unit["original_text"], "page_from": unit["page_from"],
            "protected_spans_json": json.dumps(unit["protected_spans"], ensure_ascii=False),
        }
        originals.append((pending_row, matches, replacement))
    return originals, {row["id"] for row in stored if row["kind"] == "body" and row["id"] not in used_ids}


def geometry(doc, pages, selected, role, tables):
    by_page = defaultdict(list)
    for line in selected:
        by_page[line.page].append(line)
    answer = []
    for page_no, group in sorted(by_page.items()):
        page = doc[page_no - 1]
        split, edges = pages[page_no - 1]
        columns = defaultdict(list)
        for line in group:
            columns["full" if role == "keywords" else column_for(line, split)].append(line)
        for column, rows in sorted(columns.items(), key=lambda item: min((line.x for line in item[1]))):
            rows.sort(key=lambda row: (row.baseline, row.x))
            rect = union([line.bbox for line in rows])
            size = median(line.size for line in rows)
            x0, x1 = rect[0], rect[2]
            if role == "table_header":
                table = next(box for box in tables[page_no] if contains(box, rows[0]))
                neighbors = [line for line in selected if line.page == page_no and
                             abs(line.baseline - rows[0].baseline) < size * .4]
                x1 = min([table[2], x1 + max(4, size * .7),
                          *(line.x - 2 for line in neighbors if line.x > rect[2])])
            elif role == "title":
                x0, x1 = min(x0, page.cropbox.width * .12), max(x1, page.cropbox.width * .88)
            else:
                left, right = edges.get(column, (x0, x1))
                x0 = min(x0, left) if role in {"caption", "abstract"} else x0
                x1 = max(x1, right)
            answer.append({"page": page_no, "column": column, "box": [x0, rect[1], x1, rect[3]],
                           "size": size, "first_x": rows[0].x, "lines": [line.bbox for line in rows],
                           "erasures": [box for line in rows for span in line.spans if span["text"].strip()
                                        for box in ([g["bbox"] for g in span["glyphs"] if g["char"].strip()]
                                                    if "fraction" in span else
                                                    [union([g["bbox"] for g in span["glyphs"] if g["char"].strip()])])]})
    return answer


def overbars(text, spans, masks):
    if not spans or not masks:
        return []
    marks, cursor = [], 0
    protected = mask(text, spans)
    anchors = []
    for marker in protected.markers:
        literal = protected.literal(marker)
        start = text.find(literal, cursor)
        anchors.append((start, start + len(literal), literal))
        cursor = start + len(literal)
    for span in spans:
        if span["kind"] != "inline_math": continue
        low, high = span["char_from"], span["char_to"]
        glyphs = [(glyph["bbox"], char, bool(MATH_FONT.search(part["font"])))
                  for part in span["spans"] for glyph in part["glyphs"]
                  for char in glyph["char"].translate(TRANSLIGATURE)]
        chars = "".join(item[1] for item in glyphs)
        if not masks.get(span["page"]): continue
        alignment = SequenceMatcher(None, chars, text[low:high], autojunk=False)
        eligible = [(raw + i, low + stored + i) for raw, stored, count in alignment.get_matching_blocks()
                    for i in range(count)]
        for box in masks.get(span["page"], []):
            for raw, offset in eligible:
                r, char, math = glyphs[raw]
                if (not math or not char.isalpha() or not box[0] <= (r[0] + r[2]) / 2 <= box[2]
                        or not r[1] - 2.5 <= box[1] <= r[1] + 3):
                    continue
                anchor = next(((first, literal) for first, last, literal in anchors if first <= offset < last), None)
                if anchor:
                    first, literal = anchor
                    position = len(list(re.finditer(re.escape(literal), text[:first])))
                    marks.append({"page": span["page"], "box": box, "literal": literal,
                                  "index": position, "char": offset - first})
                    break
    return marks


def plan(db, paper, source):
    paper_id = paper["id"]
    with pdf.open(source) as doc:
        lines = source_lines(db, paper_id, doc)
        author_metadata_and_folios(lines)
        sections = list(db.execute("SELECT * FROM sections WHERE paper_id=? ORDER BY ordinal", (paper_id,)))
        rows, superseded = translation_rows(db, paper, source, lines, sections)
        opening_page, opening_abstract, _ = prepare_opening(lines)
        pages, table_boxes, additions, placements, notes, preserved = [], defaultdict(list), [], [], [], []
        source_only = {id(line) for page in lines for line in page
                       if vertical_margin(line) or PANEL_LABELS.fullmatch(line.text)}
        fraction_fragments = set()
        compact_table_lines = set()
        protected_boxes = [[] for _ in doc]
        for page, raw in zip(doc, lines):
            if page.rotation:
                page.set_rotation(0)
            horizontal, vertical = vector_rules(page)
            tables = compact_tables(raw, horizontal, vertical)
            table_boxes[page.number + 1].extend(tables)
            compact_table_lines.update(id(line) for line in raw if any(contains_line(box, line) for box in tables))
            for first, last in display_operator_groups(raw):
                source_only.update((id(raw[first]), id(raw[last])))
                protected_boxes[page.number].append(union([raw[first].bbox, raw[last].bbox]))
            if paper["parser_version"] == PARSER_VERSION:
                lines[page.number] = join_fraction_lines(raw, horizontal)
            else:
                join_fraction_lines(raw, horizontal, fraction_fragments)
        reference_places = [place for row in db.execute(
            "SELECT locations_json FROM paper_references WHERE source_paper_id=?", (paper_id,))
            for place in json.loads(row[0])]
        references = {id(line) for line in matching(lines, reference_places)}
        used = set()
        previous = None
        for page, page_lines in zip(doc, lines):
            prose = [line for line in page_lines if line.role in {"text", "abstract", "reference"} and
                     id(line) not in compact_table_lines and id(line) not in source_only]
            column_evidence = [line for line in prose if not (opening_abstract and line.role == "abstract")]
            split = column_split(column_evidence, page.cropbox.width) or previous
            previous = split
            edges = {}
            for label, members in (("full", prose), ("left", [l for l in prose if split and l.right < split + 3]),
                                   ("right", [l for l in prose if split and l.x > split - 3])):
                if members:
                    edges[label] = (min(l.x for l in members), max(l.right for l in members))
            pages.append((split, edges))
            captions = blocks_by_role(page_lines, "caption")
            for number, box, caption in table_regions(page, captions):
                table_boxes[page.number + 1].append(box)
                cells = [line for line in page_lines if contains(box, line)]
                preserved.extend(id(line) for line in cells)
                header = {m[1] for line in cells for m in re.finditer(r"\b(\d+)\s+topics\b", line.text, re.I)}
                statement = " ".join(line.text for line in caption)
                quantities = re.search(r"\b(\d+)\s*(?:,|and)\s*(\d+)\s+topics\b", statement, re.I)
                if len(header) > 1 and quantities and header != set(quantities.groups()):
                    values = "、".join(sorted(header, key=int))
                    reported = "、".join(quantities.groups())
                    page_text = " ".join(line.text for line in page_lines if line.role == "text")
                    in_body = any(set(hit.groups()) == set(quantities.groups())
                                  for hit in re.finditer(r"\b(\d+)\s*(?:,|and)\s*(\d+)\s+topics\b", page_text))
                    where = "正文与表注" if in_body else "表注"
                    notes.append([page.number + 1, f"表 {number} 的列头写作 {values} 个主题，{where}写作 {reported} 个主题。原文数据列对应的实际主题数待核对。"])
                for line in cells:
                    if TABLE_LABEL.search(line.text) and any(c.isalpha() for c in line.text):
                        additions.append(("table_header", [line], None))
            additions.extend(("caption", group, None) for group in captions)
            for group in blocks_by_role(page_lines, "footnote", source_only):
                starts = [0] + [i for i, line in enumerate(group) if i and re.match(r"^\d+\s*\D", line.text)]
                for start, stop in zip(starts, starts[1:] + [len(group)]):
                    text = group[start].text
                    if not URL_TEXT.match(text) and not re.fullmatch(r"\d+\s*\w+(?:-\w+)+", text):
                        additions.append(("footnote", group[start:stop], None))

        table_lines = set(preserved) | compact_table_lines
        masks = {page.number + 1: [list(box) for kind, box in page.get_bboxlog() if kind == "fill-imgmask"
                                  and .1 < box[3] - box[1] < 1.5 and 2 < box[2] - box[0] < 24]
                 for page in doc}
        def match_title(title, row, prefix=None):
            prefix = prefix or []
            return next((prefix + row[:n] for n in range(1, len(row) + 1)
                         if normalized(" ".join(item.text for item in prefix + row[:n])) == title), None)

        for section in sections:
            title = section["title"]
            if title == "未识别章节": continue
            candidates = [line for line in lines[section["page_from"] - 1]
                          if id(line) not in references and line.role not in {"front", "margin", "reference"}]
            for line in candidates:
                row = [other for other in candidates if abs(other.baseline - line.baseline) < 1.5
                       and other.x >= line.x and other.x - line.right < 28]
                row.sort(key=lambda item: item.x)
                key = normalized(title)
                chosen = match_title(key, row)
                if not chosen and row and key.startswith(normalized(" ".join(item.text for item in row))):
                    lower = sorted((other for other in candidates if other.bold and
                                    2 < other.baseline - line.baseline <= line.size * 1.8 and
                                    line.x - line.size <= other.x <= line.x + line.size * 3),
                                   key=lambda item: (item.y, item.x))
                    chosen = match_title(key, lower, row)
                if chosen:
                    additions.append(("heading", chosen, section["id"]))
                    break
            else:
                notes.append([section["page_from"], f"章节标题位置待核对：{title}"])

        for line in (line for page in lines for line in page if line.role == "heading"):
            label = {"abstract": "摘要", "references": "参考文献", "bibliography": "参考文献"}.get(line.text.casefold())
            if label:
                used.add(id(line))
                placements.append({"role": "label", "text": label,
                                   "slots": geometry(doc, pages, [line], "heading", table_boxes)})
        title_lines = [line for line in lines[opening_page] if line.role == "front" and paper["title"] and
                       normalized(line.text) in normalized(paper["title"])]
        keywords = [line for page in lines for line in page if line.role == "keywords"]
        for role, selected in (("title", title_lines), ("keywords", keywords)):
            if selected:
                used.update(map(id, selected))
                placements.append({"role": role, "slots": geometry(doc, pages, selected, role, table_boxes)})

        for role, selected, section_id in additions:
            if not all(id(line) not in used for line in selected): continue
            used.update(map(id, selected))
            if section_id is None and sections:
                section_id = next((s["id"] for s in reversed(sections) if s["page_from"] <= selected[0].page),
                                  sections[0]["id"])
            if section_id is None: continue
            placements.append({"role": role, "extra": len(placements),
                               "slots": geometry(doc, pages, selected, role, table_boxes)})
            additions_unit = make_unit(selected)
            if role == "heading" and (prefix := re.match(r"^[A-Z](?:\.\d+)*\s+", additions_unit["original_text"])):
                additions_unit["protected_spans"].append({"kind": "protected_literal", "char_from": 0,
                                                          "char_to": len(prefix[0].rstrip())})
            additions_unit["section_id"] = section_id
            additions_unit["pdf_role"] = role
            placements[-1]["unit"] = additions_unit

        excluded, strip_prefix = set(superseded), {}
        # Legacy units already contain flattened fragments. Keep their complete source block and saved translation.
        def protect(selected):
            by_page = defaultdict(list)
            for line in selected:
                by_page[line.page].append(line.bbox)
            for page_no, boxes in by_page.items():
                protected_boxes[page_no - 1].append(union(boxes))

        legacy_pages = set()
        for row, candidates, _ in rows:
            affected = {id(line) for line in candidates} & (compact_table_lines | fraction_fragments | source_only)
            if row["id"] is None or row["kind"] != "body" or not affected:
                continue
            excluded.add(row["id"])
            source_only.update(map(id, candidates))
            protect(candidates)
            if affected & fraction_fragments:
                legacy_pages.update(line.page for line in candidates if id(line) in fraction_fragments)
        notes.extend([page, "旧库有含行内分式的段落保留原版式。已保存译文及校订可在阅读器查看。"]
                     for page in sorted(legacy_pages))
        unavailable = table_lines | source_only | references
        for row, candidates, replacement in rows:
            original = row["original_text"]
            if not original.strip() or row["id"] in excluded:
                continue
            if row["id"] is not None and candidates and candidates[0].role == "folio" and original.startswith(candidates[0].text + " "):
                strip_prefix[str(row["id"])] = len(candidates[0].text) + 1
            selected = [line for line in candidates if id(line) not in used and id(line) not in unavailable
                        and line.role != "folio"]
            if not selected and candidates:
                if row["kind"] == "body" and row["id"] is not None:
                    excluded.add(row["id"])
                continue
            if not selected:
                notes.append([row["page_from"], "原文坐标待核对，译文已移至该文件页的重排区。"])
            used.update(map(id, selected))
            spans = json.loads(row["protected_spans_json"])
            formula = any(span["kind"] == "display_formula" for span in spans) or (
                bool(selected) and all(math_only(line) for line in selected))
            if not formula and spans and MATH.search(original) and len(selected) <= 2:
                protected = mask(original, spans)
                formula = not any(char.isalpha() for char in protected.pattern.sub("", protected.text))
            if formula:
                if row["id"] is not None:
                    excluded.add(row["id"])
                protect(selected)
                continue
            placement = {"role": row["kind"], "page": row["page_from"],
                         "slots": geometry(doc, pages, selected, row["kind"], table_boxes),
                         "overbars": overbars(original, spans, masks) if any(masks.values()) else []}
            if opening_abstract and row["kind"] == "abstract":
                placement["prefix"] = "摘要　"
                for slot in placement["slots"]:
                    slot["box"][0] = min(box[0] for box in slot["lines"])
            placements.append(placement | ({"unit": replacement} if replacement else {"id": row["id"]}))
        # A saved block can be skipped by the original parser, for example after a multi-line heading.
        for page in lines:
            for line in page:
                if id(line) in used or id(line) in unavailable or line.role != "text":
                    continue
                # Keep uncertain artwork labels as part of the artwork.
                if len(line.text.split()) < 4: continue
                if (section := next((s for s in reversed(sections) if s["page_from"] <= line.page), None)):
                    unit = make_unit([line]) | {"section_id": section["id"], "pdf_role": "recovered"}
                    placements.append({"role": "recovered", "unit": unit,
                                       "slots": geometry(doc, pages, [line], "body", table_boxes)})
                    used.add(id(line))
        residual = [[line.bbox for line in page if id(line) not in used or id(line) in table_lines] for page in lines]
        return {"placements": placements, "preserve": sorted(excluded), "notes": notes, "strip_prefix": strip_prefix,
                "splits": [page[0] for page in pages], "residual": residual,
                "tables": [table_boxes[i + 1] for i in range(len(lines))], "protected": protected_boxes}
