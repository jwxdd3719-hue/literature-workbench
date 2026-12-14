import re
import unicodedata
from collections import Counter
from copy import copy
from statistics import median

import pymupdf

from ..citation_text import WEB_URL, doi_in_text, trim_link
from .abstract import extract as extract_abstract, sidebar_keywords, journal_byline, journal_year
from .layout import (
    ARXIV_STAMP, MATH, continuation, extract_page, formula_groups, heading, line_gap_text, make_unit, margin_key,
    math_only, order_page, outline_label, running_margins,
)
from .protected_geometry import compact_tables, contains_line, join_fraction_lines, vector_rules

PARSER_VERSION = "7"
KEYWORDS = re.compile(r"^(?:author\s+)?(?:key\s?words(?:\s+and\s+phrases)?|index terms)\s*[:—–-]\s*(.*)$", re.I)
SUBJECT_CLASS = re.compile(r"^(?:(?:AMS|MSC)\s+(?:(?:19|20)\d{2}\s+)?|Mathematics\s+)Subject\s+Class", re.I)
REFERENCE_NUMBER = re.compile(r"^(?:\[(\d+)\]|((?!(?:19|20)\d{2}[.)])\d+)[.)](?!\d))\s*")
YEAR = re.compile(r"\b(?:19|20)\d\d\b")
REFERENCE_START = re.compile(r"^(?:[A-Z][^\W\d_]+(?:[-’'][^\W\d_]+)*,|.{5,160}\.\s+(?:19|20)\d\d[.])")
PAREN_YEAR_START = re.compile(r"^[^\W\d_][^()?!:]{0,159}\s+\((?:18|19|20)\d{2}[a-z]?\)(?=[.,\s]|$)")
APPENDIX_HEADING = re.compile(r"^(?:Appendix\s+)?([A-Z](?:\.\d+)*)(?:[.:])?\s+(\S.{0,95})$")
ACCENTS = {"¨": "\u0308", "´": "\u0301"}
RUN_IN_ABSTRACT = re.compile(r"^abstract\s*[.:—–]\s*(?=\S)", re.I)
INTRODUCTION = re.compile(r"^(?:1\.?\s+)?introduction\.?$", re.I)
PUBLISHER_COVER = re.compile(r"^(?:this article was downloaded by\s*:|publisher\s*:)", re.I)


class PdfError(Exception):
    pass


def meaningful(lines):
    return sum(char.isalpha() for line in lines if line.role != "margin" for char in line.text)


def extracted_name(name):
    return re.sub(r"(?<=\w)([¨´])([A-Za-z])", lambda m: unicodedata.normalize("NFC", m[2] + ACCENTS[m[1]]), name)


def find_front(first, raw, metadata):
    possible_headers = [line for line in first if heading(line) and line.y < line.height * .45]
    start = next((line for line in possible_headers if line.text.casefold().rstrip(".") == "abstract"), None)
    if start is None:
        start = next((line for line in possible_headers if "introduction" in line.text.lower()), None)
    title = (metadata.get("title") or "").strip()
    if title.lower() in {"untitled", "microsoft word"} or title.lower().endswith((".tex", ".docx", ".pdf", ".dvi")):
        title = ""
    if start:
        front = [line for line in first if line.y < start.y - 1 and line.role == "text"
                 and line.y < line.height * .42]
    else:
        typical = median(line.size for line in first) if first else 10
        front = [line for line in first if line.y < line.height * .19 and line.role == "text"
                 and (line.size > typical * 1.18 or title and line.text.casefold() == title.casefold())]
    title_lines = []
    if front:
        size = max(line.size for line in front)
        largest = sorted([line for line in front if line.size >= size - 0.7 and any(c.isalpha() for c in line.text)],
                         key=lambda line: (line.y, line.x))
        for line in largest:
            if title_lines and line.y - title_lines[-1].y > size * 1.7:
                break
            title_lines.append(line)
        if not title and title_lines:
            title = " ".join(line.text for line in title_lines)
    author = (metadata.get("author") or "").strip()
    authors = [part.strip() for part in re.split(r"\s*[;；]\s*|\s+and\s+|,\s+", author) if part.strip()]
    if not authors and title_lines:
        title_bottom = max(line.bbox[3] for line in title_lines)
        candidate = [line for line in front if title_bottom - 2 <= line.y <= title_bottom + 37
                     and not re.search(r"@|\d{2,}|\b(?:University|Department|Institute|Laboratory|College)\b", line.text)]
        if candidate:
            first_y = min(line.y for line in candidate)
            name_row = [line for line in sorted(candidate, key=lambda line: line.x) if abs(line.y - first_y) <= 5]
            authors = [extracted_name(re.sub(r"^by\s+", "", name.strip(" ,*†‡"), flags=re.I)) for line in name_row
                       for name in re.split(r"\s{2,}|\s+and\s+|,\s+", line.text) if len(name.split()) >= 2]
    prologue = front + [line for line in raw if line.role in {"front", "margin"}]
    stamp_year = next((int(years[-1]) for line in prologue if ARXIV_STAMP.match(line.text)
                       and (years := YEAR.findall(line.text))), None)
    contextual = [int(match.group()) for line in prologue if re.search(
        r"copyright|proceedings|conference|©|\b(?:january|february|march|april|june|july|august|september|october|november|december)\b",
        line.text, re.I,
    )
                  for match in YEAR.finditer(line.text)]
    year = stamp_year or (Counter(contextual).most_common(1)[0][0] if contextual else None)
    doi = next((value for line in prologue if (value := doi_in_text(line.text))), None)
    if doi is None:
        doi = next((value for line in raw if re.match(r"^(?:doi\s*:|https?://(?:dx\.)?doi\.org/)", line.text, re.I)
                    and (value := doi_in_text(line.text))), None)
    for line in front:
        line.role = "front"
    return title or None, authors, year, doi


def journal_opening(pages):
    """Identify an abstract set beside publishing metadata above the first section."""
    for page in pages[:3]:
        heading_line = next((line for line in page if INTRODUCTION.fullmatch(line.text) and heading(line)), None)
        abstract = next((line for line in page if line.bold and RUN_IN_ABSTRACT.match(line.text)), None)
        if not abstract or not heading_line or not abstract.y < heading_line.y:
            continue
        block = sorted((line for line in page if line.block == abstract.block
                        and abs(line.x - abstract.x) < 5 and abstract.y <= line.y < heading_line.y),
                       key=lambda line: line.y)
        if len(block) >= 2: return heading_line, block
    return None


def prepare_opening(pages):
    if not (found := journal_opening(pages)):
        return 0, None, []
    introduction, block = found
    index = introduction.page - 1
    for page in pages[:index]:
        if any(PUBLISHER_COVER.match(line.text) for line in page):
            for line in page:
                line.role = "front"
    before_intro = [line for line in pages[index] if line is not introduction and line.y < introduction.y - .5]
    keyword_blocks = {line.block for line in before_intro if KEYWORDS.match(line.text)}
    keywords = []
    for line in before_intro:
        line.role = "keywords" if line.block in keyword_blocks else "front"
    for block_no in sorted(keyword_blocks):
        parts = [line for line in before_intro if line.block == block_no]
        lead = next(line for line in parts if KEYWORDS.match(line.text))
        trailing = sorted((line for line in parts if line is not lead), key=lambda line: (line.y, line.x))
        text = " ".join(line.text for line in [lead, *trailing])
        if match := KEYWORDS.match(text):
            keywords.extend(word.strip() for word in re.split(r"[,;•]", match[1]) if word.strip())
    for line in block:
        line.role = "abstract"
    first = copy(block[0])
    first.text = RUN_IN_ABSTRACT.sub("", first.text, count=1)
    return index, make_unit([first, *block[1:]], "abstract"), keywords


def author_year_start(text):
    return bool(text[:1].isupper() and PAREN_YEAR_START.match(text))


def reference_join(uri_targets, previous, line):
    if (match := next((m for m in WEB_URL.finditer(previous) if m.end() == len(previous)), None)):
        tail = match[0]
        following = line.text.split(maxsplit=1)[0]
        joined = trim_link(tail + following)
        targets = uri_targets.get(line.page, ())
        if joined != tail and any(uri.startswith(joined) and uri != tail for uri in targets):
            return previous, ""
        # A path separator and a visibly URL-like token can also identify an unannotated wrap.
        if (tail.endswith(("/", "-", "?", "&", "=", "#", "%", "_"))
                and re.fullmatch(r"[\w%~@/?&=+#.-]+", following)
                and re.search(r"[/_?&=%]|\.[a-z0-9]{2,}(?:\W|$)", following)):
            return previous, ""
    if re.search(r"\b10\.\d{4,9}/$", previous) and re.match(r"[\w.-]+", line.text):
        return previous, ""
    return line_gap_text(previous, line.text)


def reference_units(lines, doc=None):
    entries = []
    current = []
    left_edges = {}
    for line in lines:
        key = (line.page, line.col)
        left_edges[key] = min(left_edges.get(key, line.x), line.x)
    for line in lines:
        edge = left_edges[line.page, line.col]
        prev = current[-1] if current else None
        number = REFERENCE_NUMBER.match(line.text)
        numbered_start = number and (number[1] or abs(edge - line.x) < line.size * .8)
        same_band = prev and (prev.page, prev.col) == (line.page, line.col)
        hanging_start = (
            prev and not REFERENCE_NUMBER.match(current[0].text) and abs(line.x - edge) <= line.size * .38
            and line.text[:1].isupper()
            and (prev.x - left_edges[prev.page, prev.col] > line.size * .45
                 or same_band and line.y - prev.y > line.size * 1.65)
        )
        if numbered_start or (
            abs(edge - line.x) < line.size * .65
            and (author_year_start(line.text) or REFERENCE_START.match(line.text))
        ) or hanging_start:
            if current:
                entries.append(current)
            current = []
        current.append(line)
    if current:
        entries.append(current)
    uri_targets = {} if doc is None else {
        page: {link["uri"] for link in doc[page - 1].get_links() if link.get("uri")}
        for page in {line.page for line in lines}
    }
    found = []
    for entry in entries:
        unit = make_unit(entry, join_line=lambda previous, line: reference_join(uri_targets, previous, line))
        first = REFERENCE_NUMBER.match(entry[0].text)
        found.append({
            "original_number": (first[1] or first[2]) if first else None,
            "raw_citation": unit["original_text"], "locations": unit["locations"],
            "raw_doi": doi_in_text(unit["original_text"]),
            "issues": unit["issues"] + ([] if first or author_year_start(unit["original_text"])
                                       or REFERENCE_START.match(unit["original_text"])
                                       else ["REFERENCE_BOUNDARY_UNCERTAIN"]),
        })
    return found


def assemble(lines, doc=None, repeated_margins=(), *, references_only=False, section_locations=False,
             join_continuation=continuation):
    sections, units, abstract, refs, keywords = [], [], [], [], []
    expected = {"part": "body", "section": None}
    pending = []
    formulas, formula_members = ({}, set()) if references_only else formula_groups(lines)

    def new_section(title, page, number=None, issues=None, line=None):
        parent = None
        if number and "." in number:
            parent_number = number.rsplit(".", 1)[0]
            parent = next((item["ordinal"] for item in reversed(sections) if item["number"] == parent_number), None)
        entry = {"ordinal": len(sections) + 1, "title": title, "parent": parent, "number": number,
                 "page_from": page, "page_to": page, "issues": list(issues or [])}
        if section_locations:
            entry["part"] = expected["part"]
            if line:
                entry["locations"] = make_unit([line])["locations"]
        sections.append(entry)
        expected["section"] = entry

    def save_unit(parts, formula_number=None):
        if not parts: return
        if expected["section"] is None:
            new_section("未识别章节", parts[0].page, issues=["SECTION_BOUNDARY_UNCERTAIN"])
        unit = make_unit(parts, formula_number=formula_number)
        section = expected["section"]
        section["page_to"] = max(section["page_to"], unit["page_to"])
        unit["section"] = section["ordinal"]
        units.append(unit)

    def flush():
        save_unit(pending)
        pending.clear()

    for index, line in enumerate(lines):
        if line.role != "text": continue
        if expected["part"] == "references":
            if margin_key(line) in repeated_margins and not heading(line):
                line.role = "margin"
                continue
        appendix = APPENDIX_HEADING.fullmatch(line.text) if line.bold and not line.text.endswith(".") else None
        # References may be followed by author appendices in the same column.
        starts_appendices = (expected["part"] == "references" and refs and line.bold and (
            line.text.casefold() in {"appendix", "appendices"}
            or appendix and (line.text.startswith("Appendix ") or
                             appendix[1] == "A" and line.size >= line.body_size * 1.06)))
        if starts_appendices or (expected["part"] == "appendix" and appendix):
            flush()
            expected["part"] = "appendix"
            if not references_only:
                new_section(line.text, line.page, appendix[1] if appendix else None, line.issues, line)
            line.role = "heading"
            continue
        if heading(line):
            flush()
            name = line.text.lower().rstrip(".")
            if name == "abstract":
                expected["part"] = "abstract"
            elif name in {"references", "bibliography"}:
                expected["part"] = "references"
            else:
                if expected["part"] != "appendix":
                    expected["part"] = "body"
                number = re.match(r"^(\d+(?:\.\d+)*)", line.text)
                if not references_only:
                    new_section(line.text, line.page, number[1] if number else None, line.issues, line)
            line.role = "heading"
            continue
        if expected["part"] == "references":
            line.role = "reference"
            refs.append(line)
            continue
        if references_only: continue
        keyword = KEYWORDS.match(line.text)
        if keyword or SUBJECT_CLASS.match(line.text):
            expected["part"] = "body"
            if keyword:
                related = [line]
                for following in lines[index + 1:]:
                    if (following.page, following.col, following.block) != (line.page, line.col, line.block):
                        break
                    if heading(following) or not continuation(related[-1], following)[0]:
                        break
                    related.append(following)
                value = KEYWORDS.match(make_unit(related)["original_text"])[1]
                keywords.extend(part.strip() for part in re.split(r"[,;•]", value) if part.strip())
                for item in related:
                    item.role = "keywords"
            else:
                line.role = "front"
            continue
        if expected["part"] == "abstract":
            # Letter labels inside a neighboring diagram are not abstract text.
            if abstract and (line.page, line.col) != (abstract[-1].page, abstract[-1].col):
                if line.page == abstract[-1].page and len(line.text.split()) < 6:
                    line.role = "figure"
                    continue
                join, _ = continuation(abstract[-1], line)
                if not join:
                    expected["part"] = "body"
            if expected["part"] == "abstract":
                line.role = "abstract"
                abstract.append(line)
                continue
        if outline_label(line):
            flush()
            save_unit([line])
            continue
        if index in formula_members and index not in formulas:
            continue
        if index in formulas or math_only(line):
            flush()
            number, indices = formulas.get(index, ("", [index]))
            chosen = [lines[i] for i in indices if lines[i].role == "text"]
            save_unit(chosen, number)
            for math_line in chosen:
                math_line.role = "formula"
            continue
        if line.col == "full" and line.bold and line.size >= 12 and len(line.text) < 80 and not MATH.search(line.text):
            flush()
            new_section(line.text, line.page, issues=line.issues, line=line)
            continue
        if pending:
            join, uncertain = join_continuation(pending[-1], line)
            if not join:
                if uncertain:
                    pending[-1].issues.append("CONTINUATION_UNCERTAIN")
                    line.issues.append("CONTINUATION_UNCERTAIN")
                flush()
        pending.append(line)
    save_unit(pending)
    return sections, units, make_unit(abstract, "abstract") if abstract else None, reference_units(refs, doc), keywords


def open_pdf(path):
    try:
        doc = pymupdf.open(path, filetype="pdf")
    except (pymupdf.FileDataError, ValueError):
        raise PdfError("PDF_INVALID") from None
    if doc.needs_pass:
        doc.close()
        raise PdfError("PDF_ENCRYPTED")
    return doc


def ordered_document(doc):
    pages, raw_blocks, images, missing_pages = [], [], [], []
    for page in doc:
        lines, blocks, has_image = extract_page(page)
        horizontal, vertical = vector_rules(page)
        tables = compact_tables(lines, horizontal, vertical)
        for line in lines:
            if any(contains_line(box, line) for box in tables):
                line.role = "table"
        pages.append(join_fraction_lines(lines, horizontal))
        raw_blocks.extend(blocks)
        images.append(has_image)
        if has_image and meaningful(lines) < 24:
            missing_pages.append(page.number + 1)
    if not pages or sum(meaningful(lines) for lines in pages) < 35:
        raise PdfError("OCR_REQUIRED" if any(images) else "PDF_NO_TEXT")
    opening = prepare_opening(pages)
    marginal = running_margins(pages)
    ordered, split = [], None
    for page_lines in pages:
        in_order, split = order_page(page_lines, marginal, split)
        ordered.append(in_order)
    return pages, ordered, raw_blocks, missing_pages, opening


def parse_references(path):
    with open_pdf(path) as doc:
        pages, ordered, _, _, (index, _, _) = ordered_document(doc)
        find_front(ordered[index], pages[index], doc.metadata or {})
        linear = [line for lines in ordered for line in lines if line.role == "text"]
        return assemble(linear, doc, running_margins(pages, include_bold=True), references_only=True)[3]


def parse(path):
    with open_pdf(path) as doc:
        pages, ordered, raw_blocks, missing_pages, (index, opening_abstract, opening_keywords) = ordered_document(doc)
        title, authors, year, doi = find_front(ordered[index], pages[index], doc.metadata or {})
        linear = [line for lines in ordered for line in lines if line.role == "text"]
        sections, units, abstract, references, keywords = assemble(
            linear, doc, running_margins(pages, include_bold=True))
        abstract = opening_abstract or abstract or extract_abstract(raw_blocks)
        authors = journal_byline(raw_blocks, authors)
        year = year or journal_year(raw_blocks)
        keywords = opening_keywords or keywords or sidebar_keywords(raw_blocks)
        for page_no in missing_pages:
            following = next((i for i, unit in enumerate(units) if unit["page_from"] > page_no), len(units))
            near = units[following - 1] if following else units[0] if units else None
            if not near:
                sections.append({"ordinal": len(sections) + 1, "title": "未识别章节", "parent": None,
                                 "page_from": page_no, "page_to": page_no, "issues": ["SECTION_BOUNDARY_UNCERTAIN"]})
            section = sections[near["section"] - 1] if near else sections[-1]
            section["page_from"] = min(section["page_from"], page_no)
            section["page_to"] = max(section["page_to"], page_no)
            units.insert(following, {
                "kind": "body", "section": section["ordinal"], "original_text": "", "page_from": page_no,
                "page_to": page_no, "locations": [{"page": page_no}], "protected_spans": [], "issues": ["TEXT_GAP"],
            })
        roles = {}
        for lines in pages:
            for line in lines:
                roles.setdefault((line.page, line.block), Counter())[line.role] += 1
        for block in raw_blocks:
            votes = roles.get((block["page_no"], block["block_no"]))
            block["role"] = votes.most_common(1)[0][0] if votes else "text"
        fields = {"title": title, "authors": authors, "year": year, "author_keywords": keywords,
                  "abstract": abstract, "doi": doi}
        field_states = {key: "present" if value else "missing" for key, value in fields.items()}
        if not title:
            field_states["title"] = "needs_review"
        if abstract and abstract["issues"]:
            field_states["abstract"] = "needs_review"
        return {
            "title": title, "authors": authors, "year": year, "author_keywords": keywords, "raw_doi": doi,
            "page_count": len(pages), "field_states": field_states, "parser_version": PARSER_VERSION,
            "parse_state": "needs_review" if any(row["issues"] for row in units + sections) else "ready",
            "blocks": raw_blocks, "sections": sections, "units": ([abstract] if abstract else []) + units,
            "references": references,
        }
