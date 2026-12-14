"""Source-page vector structures that must keep their two-dimensional layout."""

from collections import defaultdict
from statistics import median

from .layout import Line, union


def vector_rules(page):
    horizontal, vertical = [], []
    for drawing in page.get_drawings():
        if "s" not in drawing["type"] or (drawing["width"] or 0) > 1.25:
            continue
        for item in drawing["items"]:
            if item[0] != "l": continue
            start, end = item[1:]
            x0, x1 = sorted((start.x, end.x))
            y0, y1 = sorted((start.y, end.y))
            if y1 - y0 < .3 and x1 - x0 >= 3:
                horizontal.append((x0, (y0 + y1) / 2, x1, len(drawing["items"]) == 1))
            elif x1 - x0 < .3 and y1 - y0 >= 2:
                vertical.append(((x0 + x1) / 2, y0, y1))
    return horizontal, vertical


def contains_line(box, line):
    midpoint = (line.x + line.right) / 2
    return box[0] - .5 <= midpoint <= box[2] + .5 and box[1] - .5 <= line.baseline <= box[3] + .5


def compact_tables(lines, horizontal, vertical):
    """Recognize short ruled grids even without a numbered caption."""
    tables = []
    for left, row_rule, right, _ in horizontal:
        if right - left < 45: continue
        dividers = defaultdict(list)
        for x, top, bottom in vertical:
            if left + 2 < x < right - 2 and row_rule - 24 <= top < bottom <= row_rule + 24:
                dividers[round(x, 1)].append((top, bottom))
        borders = [(x, min(t for t, _ in parts), max(b for _, b in parts)) for x, parts in dividers.items()
                   if any(t < row_rule - 3 and row_rule - 1.5 <= b for t, b in parts)
                   and any(t <= row_rule + 1.5 and row_rule + 3 < b for t, b in parts)]
        if len(borders) < 2: continue
        top, bottom = median(t for _, t, _ in borders), median(b for _, _, b in borders)
        if any(abs(t - top) > 3 or abs(b - bottom) > 3 for _, t, b in borders):
            continue
        box = [left - .5, top - .75, right + .5, bottom + .75]
        edges = [left, *sorted(x for x, _, _ in borders), right]
        occupied = [set(), set()]
        baselines = [[], []]
        for line in lines:
            if not contains_line(box, line): continue
            side = int(line.baseline > row_rule)
            baselines[side].append(line.baseline)
            midpoint = (line.x + line.right) / 2
            for index, (x0, x1) in enumerate(zip(edges, edges[1:])):
                if x0 <= midpoint <= x1 and x0 - 1 <= line.x <= line.right <= x1 + 1:
                    occupied[side].add(index)
        if (min(map(len, occupied)) >= 2 and len(occupied[0] & occupied[1]) >= 2
                and all(max(row) - min(row) <= 2 for row in baselines)):
            if any(line.text.casefold().startswith("table ") and line.x < right and line.right > left
                   and (0 <= top - line.bbox[3] < 24 or 0 <= line.y - bottom < 30) for line in lines):
                continue
            tables.append(box)
    return tables


def page_glyphs(lines):
    return [(index, span, glyph) for index, line in enumerate(lines) for span in line.spans for glyph in span["glyphs"]
            if glyph["char"].strip()]


def narrow_glyph_row(glyphs, upper):
    if not glyphs: return []
    baselines = [glyph["origin"][1] for _, _, glyph in glyphs]
    edge = (max if upper else min)(baselines)
    return sorted((item for item in glyphs if abs(item[2]["origin"][1] - edge) <= 1.15),
                  key=lambda item: item[2]["origin"][0])


def fraction_clusters(lines, horizontal):
    """Pair an isolated short rule with centered glyphs above and below it."""
    glyphs = page_glyphs(lines)
    result = []
    for left, rule_y, right, isolated in horizontal:
        if not isolated or not 4 <= right - left <= 36:
            continue
        near = [item for item in glyphs if left - .8 <= item[2]["bbox"][0] and item[2]["bbox"][2] <= right + .8
                and rule_y - 9 <= item[2]["origin"][1] <= rule_y + 13]
        upper = narrow_glyph_row([item for item in near if item[2]["origin"][1] < rule_y - .6], True)
        lower = narrow_glyph_row([item for item in near if item[2]["origin"][1] > rule_y + 2.0], False)
        if not upper or not lower:
            continue
        rule_mid = (left + right) / 2
        groups = [union([item[2]["bbox"] for item in row]) for row in (upper, lower)]
        if any(abs((box[0] + box[2]) / 2 - rule_mid) > max(1.25, (right - left) * .22) for box in groups):
            continue
        size = max(item[1]["size"] for item in upper + lower)
        ordinary = [item for item in glyphs if abs(item[2]["origin"][1] - (rule_y + 2.45)) < 1.35
                    and item[1]["size"] > size * 1.08
                    and (left - 26 < item[2]["bbox"][2] <= left or right <= item[2]["bbox"][0] < right + 26)]
        if not ordinary: continue
        baseline = median(item[2]["origin"][1] for item in ordinary)
        box = union([*groups, [left - .25, rule_y - .35, right + .25, rule_y + .35]])
        result.append({"page": lines[upper[0][0]].page, "bbox": box, "rule": [left, rule_y, right],
                       "numerator": "".join(item[2]["char"] for item in upper),
                       "denominator": "".join(item[2]["char"] for item in lower),
                       "baseline": baseline, "size": median(item[1]["size"] for item in ordinary),
                       "indices": sorted({item[0] for item in upper + lower + ordinary}),
                       "glyphs": [item[2] for item in upper + lower]})
    return result


def join_fraction_lines(lines, horizontal, replaced=None):
    """Join raw text fragments around inline fractions before reading-order classification."""
    fractions = fraction_clusters(lines, horizontal)
    parents = {}

    def root(index):
        while index in parents:
            index = parents[index]
        return index

    for fraction in fractions:
        first = root(fraction["indices"][0])
        for index in fraction["indices"][1:]:
            other = root(index)
            if other != first:
                parents[other] = first
    groups = defaultdict(list)
    for fraction in fractions:
        groups[root(fraction["indices"][0])].append(fraction)
    replacements, consumed = {}, set()
    for group in groups.values():
        indices = sorted({index for fraction in group for index in fraction["indices"]})
        originals = [lines[index] for index in indices]
        original_ids = {id(line) for line in originals}
        blocks = {line.block for line in originals}
        baseline = median(fraction["baseline"] for fraction in group)
        # A centered display also has stacked glyphs, but its independent source box is kept.
        left = min(line.x for line in originals)
        has_prose = any(any(len(word) >= 3 and word.isalpha() for word in span["text"].split())
                        for line in originals for span in line.spans
                        if abs(span["origin"][1] - baseline) < 1)
        near_left = any(abs(line.x - left) <= 3 and line.block in blocks and
                        6 < abs(line.baseline - baseline) < 18 and line.right - line.x > line.size * 10
                        for line in lines if id(line) not in original_ids)
        if not (has_prose or near_left):
            continue
        protected = {id(glyph) for fraction in group for glyph in fraction["glyphs"]}
        spans = []
        for line in originals:
            for span in line.spans:
                glyphs = [glyph for glyph in span["glyphs"] if id(glyph) not in protected]
                if not glyphs or not any(glyph["char"].strip() for glyph in glyphs):
                    continue
                spans.append(span | {"text": "".join(glyph["char"] for glyph in glyphs),
                                     "bbox": union([glyph["bbox"] for glyph in glyphs]), "glyphs": glyphs})
        for fraction in group:
            data = {key: value for key, value in fraction.items() if key not in {"indices", "glyphs"}}
            x0 = data["bbox"][0]
            value = f'({data["numerator"]})/({data["denominator"]})'
            spans.append({"text": value, "bbox": data["bbox"], "origin": [x0, baseline], "font": "Fraction",
                          "size": data["size"], "flags": 0, "glyphs": fraction["glyphs"], "fraction": data})
        spans.sort(key=lambda span: span["bbox"][0])
        first = originals[0]
        line = Line(first.page, first.block, union([span["bbox"] for span in spans]), spans, first.width, first.height)
        line.issues = sorted({issue for original in originals for issue in original.issues})
        line.role = first.role
        replacements[indices[0]] = line
        consumed.update(indices[1:])
        if replaced is not None:
            replaced.update(original_ids)
    return [replacements.get(index, line) for index, line in enumerate(lines) if index not in consumed]
