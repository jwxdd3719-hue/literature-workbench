"""Local reading order for single-column and ordinary two-column documents."""

import re
from dataclasses import dataclass, field
from statistics import median

NUMBERED_HEADING = re.compile(r"^(\d+(?:\.\d+)*)\.?\s+([A-Z].{1,105})$")
ARXIV_STAMP = re.compile(r"^arxiv:\s*(?:\d{4}\.\d{4,5}|[a-z-]+(?:\.[a-z]+)?/\d{7})(?:v\d+)?\b", re.I)
NAMED_HEADINGS = {
    "abstract", "introduction", "background", "related work", "methods", "methodology",
    "materials and methods", "results", "discussion", "conclusion", "conclusions",
    "acknowledgments", "acknowledgements", "references", "bibliography", "appendix",
}
FORMULA_NUMBER = re.compile(r"\(\d+(?:\.\d+)?[a-z]?\)$")
MATH = re.compile(r"[=∑∏∫≤≥±−√≠∞∈∂∇α-ωΑ-Ω]|\b[a-z]\([^)]{1,18}[|,][^)]{1,18}\)")
CAPTION = re.compile(r"^(?:fig(?:ure)?\.?|table)\s+\d+\s*[:.]", re.I)
LIST_BULLET = re.compile(r"^[•●▪◦‣]\s*")
TRANSLIGATURE = str.maketrans({"ﬁ": "fi", "ﬂ": "fl", "ﬀ": "ff", "ﬃ": "ffi", "ﬄ": "ffl"})
SECTION_NUMBER = re.compile(r"\d+(?:\.\d+)*\.?")
CMEX_LEGACY = {"X": "∑", "P": "∑"}
ISSUE_GLYPH = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffd\ue000-\uf8ff]")
PANEL_LABELS = re.compile(r"(?:\([a-z]\)\s*)+", re.I)
MATH_FACE = re.compile(r"math|symbol|cmmi|cmsy|cmex|bbold", re.I)


def union(boxes):
    x0, y0, x1, y1 = zip(*boxes)
    return [min(x0), min(y0), max(x1), max(y1)]


@dataclass
class Line:
    page: int
    block: int
    bbox: list
    spans: list
    width: float
    height: float
    text: str = field(init=False)
    size: float = field(init=False)
    bold: bool = field(init=False)
    col: str = "single"
    anchor: float = 0.0
    right_edge: float = 0.0
    role: str = "text"
    issues: list = field(default_factory=list)
    body_size: float = 0.0

    def __post_init__(self):
        self.text = "".join(span["text"] for span in self.spans).strip().translate(TRANSLIGATURE)
        self.size = max(span["size"] for span in self.spans)
        self.bold = bool(self.spans[0]["flags"] & 16)

    @property
    def x(self):
        return self.bbox[0]

    @property
    def y(self):
        return self.bbox[1]

    @property
    def right(self):
        return self.bbox[2]

    @property
    def baseline(self):
        return max(self.spans, key=lambda span: span["size"])["origin"][1]


def heading(line):
    name = " ".join(line.text.lower().split()).rstrip(".")
    if name in NAMED_HEADINGS and (line.bold or line.text.isupper() or name in {"abstract", "references", "bibliography"}):
        return True
    if not (numbered := NUMBERED_HEADING.fullmatch(line.text)):
        return False
    known = numbered[2].casefold().rstrip(".") in NAMED_HEADINGS
    prominent = (line.body_size and line.size >= max(line.body_size * 1.18, line.body_size + 1.6)
                 and len(numbered[2].split()) <= 10)
    return bool(known or prominent or (not line.text.endswith(".") and (line.bold or line.text.isupper())))


def outline_label(line):
    """Identify a numbered label whose title alone is set in bold."""
    if line.bold or not NUMBERED_HEADING.fullmatch(line.text):
        return False
    title = "".join(span["text"] for span in line.spans if span["flags"] & 16).strip().translate(TRANSLIGATURE)
    if not title or len(title.split()) > 10:
        return False
    return bool(re.fullmatch(r"\d+(?:\.\d+)*\.\s+" + re.escape(title) + r"(?:\s*\([^()]{1,24}\))?", line.text))


def extract_page(page, image_check=True):
    import pymupdf

    width, height = page.cropbox.width, page.cropbox.height
    raw = page.get_text("rawdict", flags=pymupdf.TEXTFLAGS_RAWDICT & ~pymupdf.TEXT_PRESERVE_IMAGES)
    lines = []
    blocks = []
    for block in raw["blocks"]:
        block_lines = []
        for raw_line in block.get("lines", []):
            spans = []
            for span in raw_line["spans"]:
                glyphs = [{"char": glyph["c"], "bbox": list(glyph["bbox"]), "origin": list(glyph["origin"])}
                          for glyph in span["chars"]]
                if "CMEX" in span["font"]:
                    for glyph in glyphs:
                        if glyph["char"] in CMEX_LEGACY:
                            glyph["source_char"] = glyph["char"]
                            glyph["char"] = CMEX_LEGACY[glyph["char"]]
                if glyphs:
                    spans.append({
                        "text": "".join(glyph["char"] for glyph in glyphs),
                        "bbox": list(span["bbox"]), "origin": list(span["origin"]),
                        "font": span["font"], "size": span["size"], "flags": span["flags"], "glyphs": glyphs,
                    })
            if not spans: continue
            line = Line(page.number + 1, block["number"], list(raw_line["bbox"]), spans, width, height)
            if abs(raw_line["dir"][1]) > 0.15:
                line.issues.append("ORDER_UNCERTAIN")
            if line.text:
                block_lines.append(line)
        if block_lines:
            lines.extend(block_lines)
            blocks.append({
                "page_no": page.number + 1, "block_no": block["number"], "bbox": list(block["bbox"]),
                "raw_text": "\n".join("".join(glyph.get("source_char", glyph["char"])
                                             for span in line.spans for glyph in span["glyphs"])
                                      for line in block_lines),
                "spans": [line.spans for line in block_lines],
            })
    has_image = image_check and bool(page.get_image_info())
    return lines, blocks, has_image


def running_margins(pages, *, include_bold=False):
    occurrences = {}
    for lines in pages:
        for line in lines:
            key = margin_key(line)
            if key and (include_bold or not line.bold):
                occurrences.setdefault(key, set()).add(line.page)
    return {key for key, page_ids in occurrences.items() if len(page_ids) >= 2}


def margin_key(line):
    side = "top" if line.y < line.height * .09 else "bottom" if line.y > line.height * .89 else None
    return (side, re.sub(r"\d+", "#", line.text)) if side else None


def vertical_margin(line):
    return (line.right - line.x < line.size * 2 and line.bbox[3] - line.y > line.size * 3
            and (line.right < line.width * .08 or line.x > line.width * .92))


def math_only(line):
    return (any(MATH_FACE.search(span["font"]) for span in line.spans)
            and not any(re.search(r"[A-Za-z]{2,}", span["text"])
                        for span in line.spans if not MATH_FACE.search(span["font"])))


def column_split(lines, width):
    long = [line for line in lines if line.right - line.x > width * 0.18 and not heading(line)]
    if len(long) < 6: return None
    choices = []
    for step in range(38, 63):
        x = step / 100 * width
        left = sum(line.right < x - 2 for line in long)
        right = sum(line.x > x + 2 for line in long)
        if min(left, right) >= 3:
            crossing = len(long) - left - right
            choices.append((crossing, -min(left, right), abs(step - 50), x))
    if choices:
        crossing, neg_count, _, split = min(choices)
        if crossing <= max(3, -neg_count // 2): return split
    return None


def column_for(line, split):
    if split is None or line.x < split - 4 and line.right > split + 4:
        return "full"
    return "left" if (line.x + line.right) / 2 < split else "right"


def blocks_by_role(lines, role=None, excluded=()):
    blocks = {}
    for line in lines:
        if (role is None or line.role == role) and id(line) not in excluded:
            blocks.setdefault(line.block, []).append(line)
    return list(blocks.values())


def order_page(lines, marginal, previous_split=None):
    if not lines: return [], previous_split
    width = lines[0].width
    body_size = median([line.size for line in lines if line.size > 0] or [10])
    omitted_blocks = {(line.block, line.page) for line in lines if CAPTION.match(line.text)}
    visible = []
    for line in lines:
        if line.role in {"table", "front", "abstract", "keywords", "figure", "margin"}:
            continue
        margin = margin_key(line)
        label = line.text.isdigit() and line.width * .4 < (line.x + line.right) / 2 < line.width * .6
        stamp = (ARXIV_STAMP.match(line.text) and "ORDER_UNCERTAIN" in line.issues
                 and (line.right < width * .19 or line.x > width * .81))
        if stamp or vertical_margin(line) or (margin and not line.bold and (label or margin in marginal)):
            line.role = "margin"
        elif PANEL_LABELS.fullmatch(line.text):
            line.role = "figure"
        elif line.y > line.height * 0.92 and line.size < body_size * 0.91:
            line.role = "margin"
        elif (line.block, line.page) in omitted_blocks:
            line.role = "caption"
        elif line.y > line.height * 0.78 and line.size < body_size * 0.85 and not MATH.search(line.text):
            line.role = "footnote"
        else:
            line.body_size = body_size
            visible.append(line)
    if not visible: return [], previous_split
    split = column_split(visible, width)
    if split is None and previous_split and not any(line.right - line.x > width * 0.66 for line in visible):
        if any(line.x >= previous_split for line in visible):
            split = previous_split
    if split:
        for caption in lines:
            if caption.role != "caption" or not CAPTION.match(caption.text):
                continue
            right = caption.x > split
            candidates = sorted([
                line for line in visible if (line.x > split) == right and line.bbox[3] <= caption.y + 2
                and caption.y - line.y < caption.height * .16
            ], key=lambda line: line.y, reverse=True)
            found = []
            lower_edge = caption.y
            for line in candidates:
                if lower_edge - line.bbox[3] > 56 or len(line.text) > 35 or len(line.text.split()) > 5 or heading(line):
                    break
                found.append(line)
                lower_edge = line.y
            if len(found) >= 2:
                for line in found:
                    line.role = "figure"
        visible = [line for line in visible if line.role == "text"]
    bands = {"single": [], "left": [], "right": []}
    full = []
    for line in visible:
        if split is None:
            bands["single"].append(line)
        else:
            line.col = column_for(line, split)
            (full if line.col == "full" else bands[line.col]).append(line)
    for band in filter(bool, bands.values()):
        substantial = [line for line in band if len(line.text) >= 25] or band
        starts = sorted(line.x for line in substantial)
        ends = sorted(line.right for line in substantial)
        anchor, edge = starts[len(starts) // 5], ends[len(ends) * 4 // 5]
        for line in band:
            line.anchor, line.right_edge = anchor, edge
        band.sort(key=lambda line: (round(line.baseline, 1), line.x, line.block))
        band[:] = coalesce_lines(band)
    result = []
    lower = float("-inf")
    for barrier in sorted(full, key=lambda line: (line.y, line.x)):
        cut = barrier.baseline - 0.45 * barrier.size
        for band in bands.values():
            result.extend(line for line in band if lower <= line.baseline < cut)
        result.append(barrier)
        lower = cut
    for band in bands.values():
        result.extend(line for line in band if line.baseline >= lower)
    if split is None and any(line.right - line.x <= width * .38 for line in result):
        left = [line for line in result if line.right < width * .52 and len(line.text) >= 25]
        right = [line for line in result if line.x > width * .48 and len(line.text) >= 25]
        if left and right:
            for line in left + right:
                line.issues.append("ORDER_UNCERTAIN")
    return result, split


def combined(parts):
    first = parts[0]
    group = Line(first.page, first.block, union([part.bbox for part in parts]),
                 [span for part in parts for span in part.spans], first.width, first.height)
    group.text = " ".join(part.text for part in parts)
    group.col, group.anchor, group.right_edge = first.col, first.anchor, first.right_edge
    group.issues = sorted({issue for part in parts for issue in part.issues})
    group.body_size = first.body_size
    return group


def coalesce_lines(band):
    def merge(lines, compatible):
        rows = []
        for line in lines:
            if rows and rows[-1].block == line.block and compatible(rows[-1], line):
                rows[-1] = combined([rows[-1], line])
            else:
                rows.append(line)
        return rows

    def inline(a, b):
        return (abs(a.baseline - b.baseline) < 1.2 and 0 <= b.x - a.right < b.size * 2.7
                and not FORMULA_NUMBER.fullmatch(b.text) and not (MATH.search(a.text) or MATH.search(b.text)))

    def title(a, b):
        return a.bold and b.bold and NUMBERED_HEADING.fullmatch(a.text) and abs(b.baseline - a.baseline) < b.size * 1.4

    return merge(merge(band, inline), title)


def continuation(previous, line):
    if LIST_BULLET.match(line.text): return False, False
    new_band = previous.page != line.page or previous.col != line.col
    if new_band:
        adjacent = (
            line.page == previous.page + 1 and previous.y > previous.height * .73 and line.y < line.height * .32
            or line.page == previous.page and previous.col == "left" and line.col == "right"
            and previous.y > previous.height * .63 and line.y < line.height * .52
        )
        signal = previous.text.endswith(("-", "‐", "\u00ad")) or bool(re.match(r"^[a-z(]", line.text))
        aligned = abs(line.x - line.anchor) <= line.size * .55
        similar = abs(line.size - previous.size) < 1.7
        open_sentence = not re.search(r"[.?!][”\"'\])\d]*$", previous.text)
        join = adjacent and signal and aligned and similar and open_sentence
        return join, adjacent and signal and not join and open_sentence
    gap = line.baseline - previous.baseline
    if gap < 0 or gap > line.size * 1.68:
        return False, False
    indent = line.x - line.anchor > line.size * .55 and line.x - previous.x > line.size * .45
    hanging_bullet = (LIST_BULLET.match(previous.text) and previous.block == line.block
                      and line.x - previous.x <= line.size * 1.6)
    if indent and not hanging_bullet:
        return False, False
    if (line.block != previous.block and previous.right_edge - previous.right > line.size * 2.3
            and re.search(r"[.?!][”\"'\])\d]*$", previous.text)):
        return False, False
    return True, False


def line_gap_text(previous, next_text):
    if re.search(r"\b[A-Z]{2,}[-\u2010]$", previous) and re.match(r"[A-Z]{2,}\b", next_text):
        return previous, ""
    if re.search(r"[A-Za-z][\u00ad\u2010-]$", previous) and re.match(r"[a-z]", next_text):
        if previous[-1] != "\u00ad" and (
            re.match(r"(?:based|level|scale|specific|wise|like|free|related)\b", next_text)
            or re.search(r"\b[a-z]+-[a-z]+-$", previous, re.I)
        ):
            return previous, ""
        return previous[:-1], ""
    return previous, " "


def display_operator_groups(lines):
    """Keep a split summation or integral and its neighboring math in one source region."""
    groups = []
    for index, line in enumerate(lines[:-1]):
        if not line.text.endswith(("∑", "∏", "∫")) or not any("CMEX" in span["font"] for span in line.spans):
            continue
        following = lines[index + 1]
        if ((line.page, line.block) == (following.page, following.block)
                and -.8 <= following.x - line.right < 6
                and abs(following.baseline - line.baseline) < line.size
                and not any(re.search(r"[a-zA-Z]{3,}", span["text"])
                            for part in (line, following) for span in part.spans)):
            groups.append((index, index + 1))
    return groups


def formula_groups(lines):
    """Identify numbered display regions before paragraph assembly."""
    claimed = set()
    groups = {}
    for first, last in display_operator_groups(lines):
        groups[first] = ("", [first, last])
        claimed.update((first, last))
    for index, item in enumerate(lines):
        match = FORMULA_NUMBER.search(item.text)
        if index in claimed or not match or heading(item) or any("fraction" in span for span in item.spans):
            continue
        stem = item.text[:match.start()].strip()
        if stem.strip(".,;:") and not MATH.search(stem):
            continue
        members = []
        for neighbor in range(max(0, index - 9), min(len(lines), index + 10)):
            line = lines[neighbor]
            if (line.page != item.page or line.col != item.col or heading(line)
                    or any("fraction" in span for span in line.spans)):
                continue
            vertical = 1.8 if line.block == item.block else 1.24
            if abs(line.baseline - item.baseline) > item.size * vertical or neighbor in claimed:
                continue
            if neighbor == index or not re.search(r"[A-Za-z]{4,}\s+[A-Za-z]{4,}", line.text) or (
                MATH.search(line.text) and not re.match(r"^[A-Z][a-z]{2,}\s+[a-z]{2,}", line.text)
            ):
                members.append(neighbor)
        if members and index in members:
            members.sort()
            groups[members[0]] = (match.group(), [neighbor for neighbor in members if neighbor != index] + [index])
            claimed.update(members)
    seeds = sorted(enumerate(lines), key=lambda pair: ("=" not in pair[1].text, -len(pair[1].text)))
    for index, line in seeds:
        if (index in claimed or heading(line) or line.role != "text" or not MATH.search(line.text)
                or any("fraction" in span for span in line.spans)):
            continue
        if line.x <= line.anchor + line.size * 1.25 or line.size < 7:
            continue
        if re.search(r"\b[A-Z][a-z]{3,}\s+[a-z]{3,}\b", line.text) or len(line.text) > 75:
            continue
        neighbors = [i for i in range(max(0, index - 8), min(len(lines), index + 9))
                     if i not in claimed and lines[i].page == line.page and lines[i].col == line.col
                     and lines[i].role == "text" and not heading(lines[i])
                     and not any("fraction" in span for span in lines[i].spans)
                     and abs(lines[i].baseline - line.baseline) <= line.size * 1.55
                     and lines[i].x > line.anchor + line.size
                     and not re.search(r"[A-Za-z]{4,}\s+[A-Za-z]{4,}", lines[i].text)]
        if neighbors:
            groups[neighbors[0]] = ("", neighbors)
            claimed.update(neighbors)
    return groups, claimed


def make_unit(lines, kind="body", formula_number=None, *, join_line=None):
    text = ""
    locations = []
    protected = []
    is_display = formula_number is not None
    issues = {code for line in lines for code in line.issues}
    for line in lines:
        separator = "\n" if is_display and text else ""
        if text and not is_display:
            text, separator = join_line(text, line) if join_line else line_gap_text(text, line.text)
            locations[-1]["char_to"] = min(locations[-1]["char_to"], len(text))
        start = len(text) + len(separator)
        text += separator + line.text
        locations.append({
            "page": line.page, "block_no": line.block, "bbox": line.bbox,
            "char_from": start, "char_to": len(text),
        })
        if not is_display and (MATH.search(line.text) or any(
                "CMMI" in span["font"] or span.get("protected_math") for span in line.spans)):
            protected.append({
                "kind": "inline_math", "page": line.page, "bbox": line.bbox,
                "char_from": start, "char_to": len(text), "spans": line.spans,
            })
        if not is_display:
            offset = 0
            for span in line.spans:
                if "fraction" not in span: continue
                index = line.text.find(span["text"], offset)
                if index >= 0:
                    offset = index + len(span["text"])
                    protected.append({"kind": "inline_fraction", "char_from": start + index, "char_to": start + offset,
                                      "fraction": span["fraction"]})
    if ISSUE_GLYPH.search(text):
        issues.add("GLYPH_LOSS")
    if is_display:
        stem = re.sub(re.escape(formula_number) + r"\s*$", "", text).strip() if formula_number else text
        if not stem or stem.count("(") != stem.count(")") or stem.endswith(("=", "+", "−", "/")):
            issues.add("FORMULA_TRUNCATED")
        protected.append({
            "kind": "display_formula", "number": formula_number or None, "page": lines[0].page,
            "bbox": union([line.bbox for line in lines]), "char_from": 0, "char_to": len(text),
            "spans": [span for line in lines for span in line.spans],
        })
    return {
        "kind": kind, "original_text": text, "page_from": min(line.page for line in lines),
        "page_to": max(line.page for line in lines), "locations": locations,
        "protected_spans": protected, "issues": sorted(issues),
    }
