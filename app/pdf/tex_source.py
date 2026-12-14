"""Reading order and editable source structures for full-text TeX."""

import hashlib
import json
import re
from copy import copy
from statistics import median

import pymupdf

from ..body_text import mask
from ..citation_text import citation_parts
from . import document
from .layout import (
    CAPTION, PANEL_LABELS, SECTION_NUMBER, TRANSLIGATURE, Line, blocks_by_role, column_split, continuation,
    heading, line_gap_text, make_unit, margin_key, order_page, running_margins, union,
)
from .protected_geometry import compact_tables, contains_line, join_fraction_lines, vector_rules

WATERMARK = re.compile(r"^(?:downloaded from\b|this article was downloaded by\b)", re.I)
NUMBERED = re.compile(r"^\d+(?:\.\d+)*\.\s+[A-Z]")
CAPTION_LABEL = re.compile(r"^((?:fig(?:ure)?\.?|table)\s+(\d+))\s*[:.]\s*", re.I)
LEGACY_MATH = {"TeX_CM_Maths_Symbols": {"\x01": "−"}, "informMathSymbols": {"\x88": "="},
               "TeX_CM_Maths_Extension": {"P": "∑"},
               "TeX_CM_Maths_Italic": {":": ".", "=": "/"}}
ENCODING_ISSUE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ufffd\ue000-\uf8ff]")
FIGURE_LABEL = re.compile(r"^[a-z]\)?$", re.I)


def repair_font(line):
    spans = []
    for span in line.spans:
        replacements = LEGACY_MATH.get(span["font"], {})
        if not any(glyph["char"] in replacements for glyph in span["glyphs"]):
            spans.append(span)
            continue
        glyphs = [glyph | {"char": replacements.get(glyph["char"], glyph["char"])} for glyph in span["glyphs"]]
        spans.append(span | {"text": "".join(glyph["char"] for glyph in glyphs), "glyphs": glyphs})
    result = copy(line)
    result.spans = spans
    result.text = "".join(span["text"] for span in spans).strip().translate(TRANSLIGATURE)
    return result


def source_lines(page):
    lines = join_script_lines([repair_font(line) for line in document.extract_page(page, image_check=False)[0]])
    for line in lines:
        if WATERMARK.match(line.text):
            line.role = "margin"
    return lines


def span_line(line, spans):
    result = Line(line.page, line.block, union([span["bbox"] for span in spans]), spans, line.width, line.height)
    result.col, result.anchor, result.right_edge = line.col, line.anchor, line.right_edge
    result.body_size, result.issues = line.body_size, list(line.issues)
    text, previous = "", None
    for span in spans:
        if previous and abs(span["origin"][1] - previous["origin"][1]) > line.size * .72:
            text, space = line_gap_text(text.rstrip(), span["text"].lstrip())
            text += space + span["text"].lstrip()
        else:
            text += span["text"]
        previous = span
    result.text = text.strip().replace("\u00ad", "")
    return result


def join_script_lines(lines):
    """Join PDF text fragments split on a subscript or superscript."""
    joined = []
    for line in lines:
        if joined:
            previous = joined[-1]
            first_script = next((span for span in line.spans if span["text"].strip()), line.spans[0])
            last_script = next((span for span in reversed(previous.spans) if span["text"].strip()),
                               previous.spans[-1])
            size = max(previous.size, line.size)
            if ((previous.block, previous.role) == (line.block, line.role)
                    and previous.role == "text" and previous.x < line.x
                    and -size * .55 <= line.x - previous.right <= size * .25
                    and abs(line.baseline - previous.baseline) <= size * .45
                    and min(first_script["size"], last_script["size"]) < size * .9):
                spans = [span | {"font": "MathItalic", "protected_math": True} if "Italic" in span["font"]
                         and re.fullmatch(r"[A-Za-zα-ωΑ-Ω]{1,2}", span["text"].strip())
                         else span for span in previous.spans + line.spans]
                joined[-1] = span_line(previous, spans)
                continue
        joined.append(line)
    return joined


def separate_headings(ordered):
    """Split coalesced numbered headings from prose and adjacent numbered headings."""
    results = []
    for line in ordered:
        if not (line.bold and NUMBERED.match(line.text) and len(line.spans) > 1):
            results.append(line)
            continue
        pending = []
        for span in line.spans:
            same_row = not pending or abs(span["origin"][1] - pending[-1]["origin"][1]) < 2
            new_section = (not same_row and span["flags"] & 16
                           and SECTION_NUMBER.fullmatch(span["text"].strip()))
            title_ends = pending and span["text"].strip() and not span["flags"] & 16
            if pending and (new_section or title_ends) and pending[0]["flags"] & 16:
                title = span_line(line, pending)
                if title_ends:
                    title.text = title.text.rstrip(".")
                results.append(title)
                pending = []
            pending.append(span)
        if pending:
            results.append(span_line(line, pending))
    joined = []
    for line in results:
        previous = joined[-1] if joined else None
        if (previous and previous.bold and NUMBERED.match(previous.text) and line.bold
                and not NUMBERED.match(line.text) and (line.page, line.col) == (previous.page, previous.col)
                and all(span["flags"] & 16 for span in line.spans) and not line.text.endswith((".", ":"))
                and previous.x + 6 < line.x < previous.x + 30
                and 0 < line.baseline - previous.baseline <= line.size * 1.45):
            joined[-1] = span_line(previous, previous.spans + line.spans)
        else:
            joined.append(line)
    return joined


def caption_groups(lines):
    for candidate in lines:
        if not CAPTION.match(candidate.text): continue
        other = sorted((line for line in lines if line.block == candidate.block and line is not candidate
                        and line.y > candidate.y and not CAPTION.match(line.text)), key=lambda line: line.y)
        group = [candidate]
        for line in other:
            if (line.baseline - group[-1].baseline > candidate.size * 1.7
                    or abs(line.size - group[-1].size) > 1.2 or abs(line.x - candidate.x) > 12):
                break
            group.append(line)
        yield group


def table_box(page, group, captions):
    cap = pymupdf.Rect(union([line.bbox for line in group]))
    rules = sorted((draw["rect"] for draw in page.get_drawings() if draw["rect"].height < 2
                    and draw["rect"].width > 70 and draw["rect"].x0 <= cap.x0 + 12
                    and draw["rect"].x1 >= min(cap.x1, cap.x0 + 70)), key=lambda rect: rect.y0)
    for candidates in (
        [r for r in rules if cap.y1 <= r.y0 <= min((other[0].y for other in captions
                                                    if other[0].y > cap.y1), default=page.rect.height)],
        [r for r in reversed(rules) if max((other[-1].bbox[3] for other in captions
                                            if other[-1].bbox[3] < cap.y0), default=0) <= r.y1 <= cap.y0],
    ):
        if not candidates: continue
        close = candidates[0]
        if min(abs(cap.y1 - close.y0), abs(cap.y0 - close.y1)) > 28: continue
        similar = [r for r in candidates if abs(r.x0 - close.x0) < 8 and abs(r.x1 - close.x1) < 8
                   and abs(r.y0 - close.y0) < page.rect.height * .48 and r.y0 > page.rect.height * .075]
        if len(similar) >= 2: return union([list(r) for r in similar])
    return None


def table_rows(lines, box):
    found = []
    for line in sorted((line for line in lines if contains_line(box, line)),
                       key=lambda line: (line.baseline, line.x)):
        if found and abs(found[-1][0].baseline - line.baseline) < max(2, line.size * .27):
            found[-1].append(line)
        else:
            found.append([line])
    cells = []
    for found_row in found:
        current = []
        for line in sorted(found_row, key=lambda line: line.x):
            if current and line.x - current[-1][-1].right <= line.size * .65:
                current[-1].append(line)
            else:
                current.append([line])
        cells.append(current)
    if not cells: return [], [], ["TABLE_GRID_UNCERTAIN"]
    count = max(map(len, cells))
    complete = [row for row in cells if len(row) == count]
    centers = [median((row[i][0].x + row[i][-1].right) / 2 for row in complete) for i in range(count)]
    grid, issues = [], set()
    for row in cells:
        fields = [[] for _ in range(count)]
        for group in row:
            x, right = group[0].x, group[-1].right
            column = min(range(count), key=lambda i: abs((x + right) / 2 - centers[i]))
            if count == 2 and x < box[0] + 24:
                column = 0
            if fields[column]:
                issues.add("TABLE_GRID_UNCERTAIN")
            fields[column].extend(group)
        if count == 2 and grid and not fields[0] and fields[1] and grid[-1][1]:
            grid[-1][1].extend(fields[1])
            continue
        if len(row) != count:
            issues.add("TABLE_GRID_UNCERTAIN")
        grid.append(fields)
    if count < 2:
        issues.add("TABLE_GRID_UNCERTAIN")
    units = [[cell_unit(group) if group else None for group in row] for row in grid]
    rows = [[entry["original_text"] if entry else "" for entry in row] for row in units]
    if any(ENCODING_ISSUE.search(cell) for row in rows for cell in row):
        issues.add("GLYPH_LOSS")
    return rows, units, sorted(issues)


def cell_unit(lines):
    unit = make_unit(lines, "table_cell")
    inline_boxes = {tuple(span["bbox"]) for span in unit["protected_spans"] if span["kind"] == "inline_math"}
    for location, line in zip(unit["locations"], lines, strict=True):
        # Regression tables contain fitted-variable labels and R². Their extraction is font geometry, not prose.
        if tuple(line.bbox) not in inline_boxes and any(span["size"] < line.size * .88 for span in line.spans):
            unit["protected_spans"].append(location | {"kind": "inline_math", "spans": line.spans})
        visible = ""
        prior = None
        for span in line.spans:
            if prior and span["size"] < line.size * .88 <= prior["size"] and span["bbox"][0] - prior["bbox"][2] < 3:
                prefix = visible.lstrip().translate(TRANSLIGATURE)
                if match := re.search(r"[A-Za-zα-ωΑ-Ω][A-Za-z0-9α-ωΑ-Ω]*$", prefix):
                    low = location["char_from"]
                    unit["protected_spans"].append({"kind": "protected_literal", "char_from": low + match.start(),
                                                     "char_to": low + match.end()})
            visible += span["text"]
            prior = span
    return unit


def figure_box(page, group, captions, lines):
    cap = pymupdf.Rect(union([line.bbox for line in group]))
    prose = [line for line in lines if line.role == "text" and len(line.text) > 34]
    split = column_split(prose, page.cropbox.width)
    center = (cap.x0 + cap.x1) / 2
    full = not split or cap.x0 < split < cap.x1
    left, right = (0, page.rect.width) if full else ((0, split) if center < split else (split, page.rect.width))
    graphics = [pymupdf.Rect(info["bbox"]) for info in page.get_image_info()]
    graphics += [draw["rect"] for draw in page.get_drawings() if
                 draw["rect"].width > 1 and draw["rect"].height > 1]
    graphics = [rect for rect in graphics if
                rect.width < page.rect.width * .98 and rect.height < page.rect.height * .80
                and rect.y0 > page.rect.height * .07 and rect.y1 < page.rect.height * .96]
    column_graphics = [rect for rect in graphics if left <= (rect.x0 + rect.x1) / 2 <= right]
    candidates = []
    for direction in (-1, 1):
        def distance(rect):
            return cap.y0 - rect.y1 if direction < 0 else rect.y0 - cap.y1

        barriers = [pymupdf.Rect(line.bbox) for line in prose
                    if line not in group and left < (line.x + line.right) / 2 < right]
        barriers += [pymupdf.Rect(union([line.bbox for line in other])) for other in captions if other is not group
                     and left < (other[0].x + other[0].right) / 2 < right]
        extent = min((distance(rect) for rect in barriers if distance(rect) > 3), default=page.rect.height * .54)
        window = sorted((rect for rect in column_graphics if -1 <= distance(rect) <= extent + 1), key=distance)
        if not window or distance(window[0]) > page.rect.height * .13:
            continue
        local = [window[0]]
        for rect in window[1:]:
            gap = rect.y0 - max(r.y1 for r in local) if direction > 0 else min(r.y0 for r in local) - rect.y1
            if gap > 25: break
            local.append(rect)
        clip = pymupdf.Rect(union([list(rect) for rect in local]))
        if clip.width < 27 or clip.height < 12:
            continue
        candidates.append((len(local), -distance(local[0]), clip, direction))
    if not candidates: return None
    _, _, clip, direction = max(candidates, key=lambda entry: entry[:2])
    # Panels can straddle columns or have large gaps. Expand only inside a
    # figure band with no intervening prose or competing figure caption.
    if (band := figure_band(page, group, captions, prose, cap, clip, graphics, direction)):
        clip, left, right = band, 0, page.rect.width
    # Panel numbers and node/axis labels are usually text glyphs surrounding vector art.
    labels = [line for line in lines if left < (line.x + line.right) / 2 < right and line not in group
              and (line.role == "figure" or PANEL_LABELS.fullmatch(line.text) or FIGURE_LABEL.fullmatch(line.text))
              and clip.y0 - 22 <= line.y <= clip.y1 + 22 and clip.x0 - 18 <= line.right
              and line.x <= clip.x1 + 18 and (line.y >= cap.y1 - 1 if direction > 0 else line.bbox[3] <= cap.y0 + 1)]
    clip = pymupdf.Rect(union([list(clip), *(line.bbox for line in labels)]))
    clip.x0, clip.x1 = max(0, clip.x0 - 4), min(page.rect.width, clip.x1 + 4)
    clip.y0, clip.y1 = max(0, clip.y0 - 4), min(page.rect.height, clip.y1 + 4)
    return list(clip)


def figure_band(page, group, captions, prose, cap, clip, graphics, direction):
    other_captions = [pymupdf.Rect(union([line.bbox for line in other]))
                      for other in captions if other is not group]
    if any(other.y0 < cap.y1 + 4 and other.y1 > cap.y0 - 4 for other in other_captions):
        return None
    obstacles = [pymupdf.Rect(line.bbox) for line in prose if line not in group] + other_captions
    if direction > 0:
        top = cap.y1
        bottom = min((box.y0 for box in obstacles if box.y1 > top), default=page.rect.height * .94)
    else:
        bottom = cap.y0
        top = max((box.y1 for box in obstacles if box.y0 < bottom), default=page.rect.height * .07)
    if clip.y0 < top - 2 or clip.y1 > bottom + 2:
        return None
    artwork = [rect for rect in graphics if top <= rect.y0 and rect.y1 <= bottom]
    if not artwork: return None
    complete = pymupdf.Rect(union([list(rect) for rect in artwork]))
    if complete.width > page.rect.width * .54 and (
            complete.width > clip.width * 1.35 or complete.height > clip.height * 1.35):
        return complete | clip
    return None


def figure_boxes(page):
    """Find figure regions in a saved plan's original page."""
    _, structures = source_page(page, source_lines(page))
    return {unit["number"]: unit["asset"]["bbox"] for unit in structures if "asset" in unit}


def display_fraction_regions(page, lines):
    """Locate wide display fractions from a filled rule and centered text rows."""
    regions = []
    for drawing in page.get_drawings():
        rule = drawing["rect"]
        if not ("f" in drawing["type"] and 48 <= rule.width <= page.rect.width * .92
                and 0 < rule.height <= 1):
            continue
        center = (rule.x0 + rule.x1) / 2
        candidates = [line for line in lines if line.role == "text"
                      and rule.x0 - 2 <= line.x < line.right <= rule.x1 + 2]
        numerator = [line for line in candidates if rule.y0 - 16 <= line.baseline <= rule.y0 - 2]
        denominator = [line for line in candidates if rule.y1 + 3 <= line.baseline <= rule.y1 + 15]
        if not numerator or not denominator:
            continue
        rows = [pymupdf.Rect(union([line.bbox for line in row])) for row in (numerator, denominator)]
        if (any(row.width < rule.width * .40 or abs((row.x0 + row.x1) / 2 - center) > rule.width * .09
                for row in rows) or any("://" in line.text for line in numerator + denominator)):
            continue
        parts = numerator + denominator
        for line in lines:
            if (line.role == "text" and rule.x1 <= line.x <= rule.x1 + 24
                    and abs(line.baseline - rule.y1) <= 7
                    and re.fullmatch(r"[.,;:]|\(\d+[a-z]?\)", line.text)):
                parts.append(line)
        bbox = pymupdf.Rect(union([list(rule), *(line.bbox for line in parts)]))
        bbox += (-1, -1, 1, 1)
        # A large operator's font box can overlap an introductory label above
        # the equation even when the ink is below it. Keep that label in prose.
        first_baseline = min(line.baseline for line in numerator)
        above = [line.bbox[3] for line in lines if line not in parts
                 and line.x < bbox.x1 and line.right > bbox.x0
                 and bbox.y0 < line.bbox[3] < first_baseline]
        if above:
            bbox.y0 = max(above) + .2
        regions.append((parts, list(bbox & page.rect)))
    return regions


def fill_table(unit, lines, box, caption=()):
    rows, cells, issues = table_rows(lines, box)
    unit.update(table={"rows": rows, "bbox": box}, cell_units=cells, issues=sorted(set(unit["issues"]) | set(issues)))
    for line in lines:
        if line not in caption and contains_line(box, line):
            line.role = "table"


def source_page(page, lines):
    groups = list(caption_groups(lines))
    structures = []
    for group in groups:
        label = CAPTION_LABEL.match(group[0].text)
        caption = make_unit(group)
        caption["number"] = label[2]
        if label[1].lower().startswith("table"):
            caption["kind"] = "table"
            if (box := table_box(page, group, groups)):
                fill_table(caption, lines, box, group)
            else:
                caption["issues"].append("TABLE_GRID_UNCERTAIN")
        else:
            caption["kind"] = "figure"
            if (box := figure_box(page, group, groups, lines)):
                caption["asset"] = {"page": page.number + 1, "bbox": box}
                for line in lines:
                    if line not in group and contains_line(box, line) and len(line.text) < 35:
                        line.role = "figure"
            else:
                caption["issues"].append("FIGURE_CROP_UNCERTAIN")
        for line in group:
            line.role = "caption"
        structures.append(caption)
    horizontal, vertical = vector_rules(page)
    for box in compact_tables(lines, horizontal, vertical):
        if any("table" in structure and pymupdf.Rect(structure["table"]["bbox"]).intersects(pymupdf.Rect(box))
               for structure in structures):
            continue
        table = {"kind": "table", "original_text": "", "page_from": page.number + 1, "issues": [],
                 "locations": [{"page": page.number + 1, "bbox": box}], "protected_spans": []}
        fill_table(table, lines, box)
        structures.append(table)
    for parts, box in display_fraction_regions(page, lines):
        number = next((line.text for line in parts if re.fullmatch(r"\(\d+[a-z]?\)", line.text)), "")
        unit = make_unit(parts, "formula", number)
        # The graphical rule and layered glyphs are part of the equation.
        # Keep the original display until a complete TeX expression is supplied.
        unit["source_formula_box"] = box
        for line in parts:
            line.role = "formula"
        structures.append(unit)
    return join_fraction_lines(lines, horizontal), structures


def continuation_for_tex(previous, line):
    ordinary, uncertain = continuation(previous, line)
    if not ordinary and previous.page == line.page and previous.col == "left" and line.col == "right":
        # The right column can begin partway down the opening page, below the abstract.
        if (previous.y > line.height * .64 and line.y < line.height * .69
                and re.match(r"[a-z]", line.text) and abs(line.x - line.anchor) < line.size * .45
                and abs(line.size - previous.size) < 1 and not re.search(r"[.?!][”\"'\])\d]*$", previous.text)):
            return True, False
    return ordinary, uncertain


def note_groups(lines):
    return [make_unit(sorted(group, key=lambda line: (line.y, line.x)), "footnote")
            for group in blocks_by_role(lines, "footnote")]


def endnotes(ordered):
    page, column = None, None
    for line in ordered:
        if line.bold and re.fullmatch(r"endnotes?", line.text, re.I):
            page, column = line.page, line.col
            line.role = "front"
        elif (line.page, line.col) == (page, column):
            if heading(line) and not re.match(r"^\d+\s", line.text):
                page, column = None, None
            else:
                line.role = "footnote"


def source_item(unit, chapter, subsection, document_id):
    places = unit["locations"]
    source = unit["original_text"].strip().replace("\u00ad", "")
    issues = set(unit["issues"])
    if ENCODING_ISSUE.search(source):
        issues.add("GLYPH_LOSS")
    formula = next((s for s in unit["protected_spans"] if s["kind"] == "display_formula"), None)
    kind = "formula" if formula else unit["kind"]
    item = {"kind": kind, "chapter": chapter, "subsection": subsection, "source": source,
            "page": unit["page_from"], "locations": places, "issues": sorted(issues),
            "translate": bool(source and kind != "formula" and any(char.isalpha() for char in source))}
    for key in ("number", "asset", "table", "level", "source_formula_box"):
        if key in unit:
            item[key] = unit[key]
    if formula:
        item["formula"] = formula
        if "source_formula_box" in unit:
            item["issues"] = sorted(issues - {"FORMULA_TRUNCATED", "GLYPH_LOSS"})
        elif (not formula.get("number") or not source.endswith(formula["number"]) or "FORMULA_TRUNCATED" in issues
                or ENCODING_ISSUE.search(source)):
            item["issues"] = sorted(set(item["issues"]) | {"FORMULA_STRUCTURE_UNCERTAIN"})
    else:
        protected = mask(unit["original_text"], unit["protected_spans"])
        item["markers"] = protected.markers
        item["masked_source"] = protected.text
        item["prompt_source"] = ENCODING_ISSUE.sub("�", protected.for_model(protected.text)).replace("\u00ad", "")
    identity = [document_id, kind, [(p["page"], [round(n, 2) for n in p.get("bbox", ())]) for p in places], source]
    item["id"] = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()[:24]
    if "asset" in item:
        item["asset"]["path"] = "assets/" + item["id"] + ".png"
    return item


def plan(pdf_path):
    with open(pdf_path, "rb") as source:
        document_id = hashlib.file_digest(source, "sha256").hexdigest()
    with document.open_pdf(pdf_path) as doc:
        pages, structures, missing, ordered_pages = [], [], [], []
        for page in doc:
            if page.rotation:
                page.set_rotation(0)
            lines = source_lines(page)
            if document.meaningful(lines) < 24 and page.get_image_info():
                missing.append(page.number + 1)
            lines, extras = source_page(page, lines)
            structures.extend(extras)
            pages.append(lines)
        if not pages or sum(document.meaningful(lines) for lines in pages) < 35:
            raise document.PdfError("OCR_REQUIRED" if missing else "PDF_NO_TEXT")
        opening, abstract, _ = document.prepare_opening(pages)
        margins = running_margins(pages, include_bold=True)
        split = None
        for lines in pages:
            for line in lines:
                if margin_key(line) in margins and not heading(line):
                    line.role = "margin"
            ordered, split = order_page(lines, margins, split)
            # A repeated numbered note can share a running-margin key across pages.
            # Recover it only in the TeX plan and leave page labels and watermarks out.
            body_size = median([line.size for line in lines if line.size > 0] or [10])
            for line in lines:
                if (line.role == "margin" and line.y > .78 * line.height and line.size < .85 * body_size
                        and re.match(r"^\d{1,3}[.)]\s+[A-Z]", line.text)
                        and len(re.findall(r"[A-Za-z]{2,}",line.text)) >= 5
                        and line.text.endswith((".", "?", "!"))):
                    line.role = "footnote"
            ordered = separate_headings(ordered)
            endnotes(ordered)
            ordered_pages.append(ordered)
        title, authors, _, _ = document.find_front(ordered_pages[opening], pages[opening], doc.metadata or {})
        linear = [line for lines in ordered_pages for line in lines if line.role == "text"]
        sections, units, other_abstract, _, _ = document.assemble(
            linear, doc, margins, section_locations=True, join_continuation=continuation_for_tex)
        references = document.parse_references(pdf_path)
        reference_pages = {location["page"] for ref in references for location in ref["locations"]}
        page_links = {page: [link for link in doc[page - 1].get_links() if
                             (link.get("uri") or "").startswith(("http://", "https://"))]
                      for page in reference_pages}
        for rank, ref in enumerate(references, 1):
            ref["ordinal"] = rank
            ref["parts"] = citation_parts(ref["raw_citation"])
            existing = {part.get("href") for part in ref["parts"]}
            ref["source_links"] = []
            for location in ref["locations"]:
                for link in page_links[location["page"]]:
                    if (link["uri"] not in existing and
                            pymupdf.Rect(location["bbox"]).intersects(link["from"])):
                        ref["source_links"].append(link["uri"])
                        existing.add(link["uri"])
        page_order = {}
        for rank, line in enumerate(linear):
            page_order.setdefault(line.page, []).append((rank, line))
        for page in missing:
            structures.append({"kind": "gap", "original_text": "", "page_from": page,
                               "locations": [{"page": page}], "issues": ["TEXT_GAP"], "protected_spans": []})
        for lines, ordered in zip(pages, ordered_pages):
            by_location = {(line.block, tuple(line.bbox)): line for line in (*lines, *ordered)}
            structures.extend(note_groups(by_location.values()))

    def rank(unit):
        place = next(iter(unit["locations"]), {"page": unit["page_from"]})
        case = page_order.get(place["page"], [])
        if not case or "bbox" not in place:
            return next((entries[0][0] - .5 for page, entries in page_order.items() if page > place["page"]),
                        len(linear) + .5)
        x0, y0, x1, y1 = place["bbox"]
        exact = next((i for i, line in case if line.bbox == place["bbox"]), None)
        if exact is not None: return exact
        if x1 - x0 > case[0][1].width * .66:
            earlier = [i for i, line in case if line.y < y0]
            return max(earlier, default=case[0][0] - 1) + .5
        same_col = [(i, line) for i, line in case if x0 < line.right and x1 > line.x]
        earlier = [i for i, line in same_col if (line.y < y0 or (line.y == y0 and line.x < x0))]
        return max(earlier, default=(same_col[0][0] - 1 if same_col else case[0][0] - 1)) + .5

    front = [abstract or other_abstract] if abstract or other_abstract else []
    if title:
        title_lines = [line for line in pages[opening] if line.role == "front" and
                       line.text.casefold() in title.casefold() and len(line.text) > 4]
        front.insert(0, {"kind": "title", "original_text": title, "page_from": opening + 1,
                         "locations": make_unit(title_lines)["locations"] if title_lines else [{"page": opening + 1}],
                         "issues": [], "protected_spans": []})
    items = [source_item(unit, 0, 0, document_id) for unit in front]
    parents = {}
    section_units = []
    for section in sections:
        sid, parent = section["ordinal"], section["parent"]
        parents[sid] = (parents[parent][0], parents[parent][1] + 1) if parent else (sid, 1)
        section_units.append({"kind": "heading", "original_text": section["title"], "section": sid,
                              "page_from": section["page_from"], "locations": section.get("locations", []),
                              "issues": section["issues"], "protected_spans": [],
                              "level": parents[sid][1], "number": section["number"]})
    current = 0
    for unit in sorted(section_units + units + structures, key=rank):
        current = unit.get("section", current)
        chapter = parents.get(current, (0, 0))[0]
        item = source_item(unit, chapter, current, document_id)
        items.append(item)
        if "cell_units" not in unit: continue
        grid = []
        for row in unit["cell_units"]:
            keys = []
            for cell in row:
                if cell is None:
                    keys.append(None)
                    continue
                descriptor = source_item(cell, chapter, current, document_id)
                descriptor["translate"] = bool(re.search(r"\b[A-Za-z]{2,}\b", descriptor["masked_source"]))
                literal = {"Yes": "是", "No": "否", "Year": "年份", "Country": "国家"}.get(descriptor["source"])
                if literal:
                    descriptor["translate"] = False
                    descriptor["literal_translation"] = literal
                descriptor["table_id"] = item["id"]
                items.append(descriptor)
                keys.append(descriptor["id"])
            grid.append(keys)
        item["table"]["cell_ids"] = grid
    appendix_chapter = next((parents[section["ordinal"]][0] for section in sections if section["part"] == "appendix"), None)
    return {"title": title, "authors": authors, "sections": sections, "items": items,
            "references": references, "references_before": appendix_chapter,
            "source_sha256": document_id, "pages": len(pages)}
